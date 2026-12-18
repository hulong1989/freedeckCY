"""Mod / 加载器配置文件编辑器核心（纯 stdlib、离线、可独立测试）。

本模块负责「Mod 配置编辑器」的全部纯逻辑，不 import ``config`` / ``decky`` /
``mod_manager``，因此可以在普通 Python 环境单独运行与测试：

- :func:`discover_configs`：只扫描 ``game_root`` 内的**已知位置**（不做全盘扫描），
  返回可编辑的配置文件列表；
- :func:`read_config`：按配置 id 读取 UTF-8 文本与备份列表；
- :func:`save_config`：按配置 id 校验并原子保存，保存前自动备份原文件；
- :func:`restore_backup`：把指定备份（默认最新）写回配置，写回前先备份当前内容；
- :func:`list_backups`：只读列出某个配置的备份（最新在前）。

发现范围（只认以下位置，其余一律不扫）::

    BepInEx/config/**                  .cfg/.ini/.json/.toml/.yaml/.yml/.txt
    Mods/*/config*.json                SMAPI（mod_name = Mods 子目录名）
    UserData/MelonPreferences.cfg      MelonLoader
    MelonLoader/Preferences/*.cfg      MelonLoader
    Data/SKSE/Plugins/*.{ini,json,toml} SKSE
    ReShade.ini                        可选

安全约束
--------
- 配置 id 固定为 ``cfg-<sha1(相对路径 POSIX)[:12]>``；所有读写/恢复接口只接受
  这个 id，**不接受任意路径**，且每次都会重新扫描已知位置来定位目标；
- 目标路径必须位于 ``game_root`` 内，逐级 ``lstat`` 拒绝符号链接（文件或父目录），
  ``realpath`` 再次兜底；备份文件同样必须在 ``config_backups`` 目录内；
- 单文件 ≤ 1 MB、必须是 UTF-8 文本且不含 NUL；二进制 / 超限 / 符号链接 / 隐藏
  目录里的文件在发现阶段跳过并尽量给出可读 warning；
- 备份写入 ``<mods_root>/<game_id>/config_backups/<config_id>/<UTC时间戳>.bak``，
  文件 0600、目录 0700，只保留最近 10 份；备份内容为原始字节，恢复时不改写；
- 保存/恢复采用「同目录临时文件 + fsync + os.replace」，保留原文件权限位
  （新文件默认 0644）；写失败不会破坏原文件，备份失败则中止写入。

返回值均为 JSON-safe dict。单进程内用一把 ``RLock`` 串行化配置读写；跨进程并发
不在本模块保证范围内。
"""

from __future__ import annotations

import errno
import hashlib
import json
import logging
import os
import re
import stat
import tempfile
import threading
from datetime import datetime, timezone
from typing import Any, Callable, Dict, List, NamedTuple, Optional, Tuple

logger = logging.getLogger("freedeckcy.mod_config")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "discover_configs",
    "read_config",
    "save_config",
    "restore_backup",
    "list_backups",
    "MAX_CONFIG_BYTES",
    "MAX_BACKUPS",
    "MAX_BEPINEX_CONFIGS",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

CONFIG_ID_PREFIX = "cfg-"
MAX_CONFIG_BYTES = 1024 * 1024
MAX_BACKUPS = 10

# 发现阶段的展示上限 / 安全上限。BepInEx/config 按需求最多展示 200 个文件；
# 其余位置按硬上限保护，避免异常目录拖慢扫描。
MAX_BEPINEX_CONFIGS = 200
MAX_BEPINEX_CATALOG = 2000
MAX_BEPINEX_SCAN_DIRS = 2000
MAX_SMAPI_MOD_DIRS = 2000
MAX_SMAPI_CATALOG = 2000
MAX_MELON_CATALOG = 500
MAX_SKSE_CATALOG = 500
MAX_WARNINGS = 100

_BEPINEX_EXTENSIONS = frozenset({".cfg", ".ini", ".json", ".toml", ".yaml", ".yml", ".txt"})
_SKSE_EXTENSIONS = frozenset({".ini", ".json", ".toml"})

_EXTENSION_FORMATS: Dict[str, str] = {
    ".json": "json",
    ".cfg": "cfg",
    ".ini": "ini",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".txt": "text",
}

_CONFIG_ID_RE = re.compile(r"^cfg-[0-9a-f]{12}$")
# 备份 id 必须是单层安全文件名：字母数字开头，只含字母数字/点/下划线/连字符。
_BACKUP_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_CONFIG_LOCK = threading.RLock()
_JSON_BOM = "\ufeff"


class _Candidate(NamedTuple):
    """一个「按已知位置规则找到的候选配置」的元数据（未做内容校验）。"""

    relpath: str
    name: str
    format: str
    scope: str
    mod_id: str
    mod_name: str
    category: str


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _rel_posix(base: str, full: str) -> str:
    """返回相对 base 的 POSIX 风格路径（用于 item.path / id 计算）。"""
    return os.path.relpath(full, base).replace(os.sep, "/")


def _is_within(root: str, target: str) -> bool:
    """target 是否位于 root 内（两者都应是 realpath）。"""
    try:
        return os.path.commonpath([root, target]) == root
    except (ValueError, OSError):
        return False


def _config_id(relpath: str) -> str:
    """配置 id：``cfg-<sha1(relpath)[:12]>``。"""
    digest = hashlib.sha1(relpath.encode("utf-8")).hexdigest()[:12]
    return f"{CONFIG_ID_PREFIX}{digest}"


def _format_for_ext(path: str) -> Optional[str]:
    return _EXTENSION_FORMATS.get(os.path.splitext(path)[1].lower())


def _validate_game_id(value: Any) -> str:
    """game_id 必须是单层安全名字（会拼进备份目录）。"""
    text = str(value or "").strip()
    if not text:
        raise ValueError("game_id 不能为空")
    if len(text) > 128:
        raise ValueError("game_id 过长（最多 128 字符）")
    if text in {".", ".."} or "/" in text or "\\" in text or ":" in text:
        raise ValueError(f"game_id 非法：{text!r}")
    if _CONTROL_RE.search(text):
        raise ValueError("game_id 包含控制字符")
    return text


def _validate_config_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("config_id 不能为空")
    if not _CONFIG_ID_RE.match(text):
        raise ValueError("config_id 非法：必须是列表返回的 cfg- 开头 id")
    return text


def _validate_backup_id(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("备份 id 不能为空")
    if text in {".", ".."} or not _BACKUP_ID_RE.match(text):
        raise ValueError("备份 id 非法：只允许单层安全文件名")
    return text


def _normalize_game_root(game_root: Any) -> str:
    raw = "" if game_root is None else str(game_root).strip()
    if not raw:
        raise ValueError("游戏目录不能为空")
    path = os.path.realpath(os.path.abspath(os.path.expanduser(raw)))
    if not os.path.isdir(path):
        raise ValueError("游戏目录不存在")
    return path


def _mods_root_abs(mods_root: Any) -> str:
    raw = "" if mods_root is None else str(mods_root).strip()
    if not raw:
        raise ValueError("Mod 数据目录不可用")
    return os.path.realpath(os.path.abspath(os.path.expanduser(raw)))


class _Warnings:
    """收集用户可见的中文 warning，限制数量并去重。"""

    def __init__(self, limit: int = MAX_WARNINGS) -> None:
        self.items: List[str] = []
        self._limit = limit
        self._truncated = False

    def add(self, message: str) -> None:
        text = str(message or "").strip()
        if not text or text in self.items:
            return
        if len(self.items) >= self._limit:
            if not self._truncated:
                self.items.append("……更多提示已省略")
                self._truncated = True
            return
        self.items.append(text)


def _emit_warn(warn: Optional[Callable[[str], None]], message: str) -> None:
    if warn is not None:
        try:
            warn(message)
        except Exception:  # warning 回调不能影响扫描
            logger.debug("mod_config warning callback failed", exc_info=True)


# ---------------------------------------------------------------------------
# 安全路径 / 文件读取
# ---------------------------------------------------------------------------


def _probe_file(
    root: str, relpath: str
) -> Tuple[Optional[str], Optional[os.stat_result], str]:
    """逐级 lstat 一个相对路径，不跟随符号链接。

    返回 ``(full_path, lstat_result, reason)``；成功时 reason 为空字符串，失败时
    reason 为 ``missing`` / ``symlink`` / ``outside`` / ``not-regular`` /
    ``unreadable`` / ``invalid``。
    """
    parts = [part for part in str(relpath or "").split("/") if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        return None, None, "invalid"
    current = root
    for part in parts[:-1]:
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            return None, None, "missing"
        except OSError:
            return None, None, "unreadable"
        if stat.S_ISLNK(st.st_mode):
            return None, None, "symlink"
        if not stat.S_ISDIR(st.st_mode):
            return None, None, "missing"
    full = os.path.join(current, parts[-1])
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return None, None, "missing"
    except OSError:
        return None, None, "unreadable"
    if stat.S_ISLNK(st.st_mode):
        return None, None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, None, "not-regular"
    real = os.path.realpath(full)
    if not _is_within(root, real):
        return None, None, "outside"
    return full, st, ""


def _read_limited_bytes(full: str, label: str = "配置") -> Tuple[bytes, os.stat_result]:
    """读取普通文件（≤1MB），不跟随符号链接；返回 (bytes, fstat)。"""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(full, flags)
    except FileNotFoundError:
        raise
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError(f"{label}路径包含符号链接，拒绝读取") from exc
        raise ValueError(f"无法读取{label}：{exc.strerror or exc}") from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"{label}不是普通文件")
        if st.st_size > MAX_CONFIG_BYTES:
            raise ValueError(f"{label}超过 1MB 上限")
        chunks: List[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_CONFIG_BYTES:
                raise ValueError(f"{label}超过 1MB 上限")
            chunks.append(chunk)
        return b"".join(chunks), st
    except OSError as exc:
        raise ValueError(f"无法读取{label}：{exc.strerror or exc}") from exc
    finally:
        os.close(fd)


def _decode_text(data: bytes, label: str = "配置") -> str:
    """UTF-8 解码（容忍并去掉开头 BOM），拒绝 NUL 与非法 UTF-8。"""
    if b"\x00" in data:
        raise ValueError(f"{label}包含 NUL 字符，可能是二进制文件")
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"{label}不是有效的 UTF-8 文本") from exc


def _fsync_dir(path: str) -> None:
    """尽力 fsync 目录（失败忽略：某些文件系统不支持目录 fsync）。"""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _atomic_write_bytes(
    target: str, data: bytes, mode: int, label: str = "配置"
) -> None:
    """同目录临时文件 + fsync + os.replace 原子写；失败清理临时文件。"""
    parent = os.path.dirname(target) or "."
    tmp_path: Optional[str] = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".mod-config-", suffix=".tmp", dir=parent)
    except OSError as exc:
        raise ValueError(f"写入{label}失败：{exc.strerror or exc}") from exc
    try:
        try:
            handle = os.fdopen(fd, "wb")
        except Exception:
            os.close(fd)
            raise
        with handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        tmp_path = None
        _fsync_dir(parent)
    except Exception as exc:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if isinstance(exc, ValueError):
            raise
        raise ValueError(f"写入{label}失败：{exc}") from exc


# ---------------------------------------------------------------------------
# 备份目录 / 备份读写
# ---------------------------------------------------------------------------


def _find_existing_backup_dir(
    mods_root: Any, game_id: str, config_id: str
) -> Optional[str]:
    """返回已存在的备份目录；路径不存在或包含符号链接 / 非目录时返回 None（绝不跟随）。"""
    base = _mods_root_abs(mods_root)
    current = base
    for part in (game_id, "config_backups", config_id):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return None
    return current


def _ensure_backup_dir(mods_root: Any, game_id: str, config_id: str) -> str:
    """创建（或复用）备份目录，逐级拒绝符号链接；新建目录统一 0700。"""
    base = _mods_root_abs(mods_root)
    try:
        st = os.lstat(base)
    except FileNotFoundError:
        try:
            os.makedirs(base, mode=0o700)
        except OSError as exc:
            raise ValueError(f"无法创建备份目录：{exc.strerror or exc}") from exc
        try:
            os.chmod(base, 0o700)
        except OSError:
            pass
    except OSError as exc:
        raise ValueError(f"无法访问 Mod 数据目录：{exc.strerror or exc}") from exc
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ValueError("Mod 数据目录不可用")

    current = base
    for part in (game_id, "config_backups", config_id):
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except FileNotFoundError:
            try:
                os.mkdir(current, 0o700)
            except FileExistsError:
                try:
                    st = os.lstat(current)
                except OSError as exc:
                    raise ValueError(f"无法创建备份目录：{exc.strerror or exc}") from exc
            except OSError as exc:
                raise ValueError(f"无法创建备份目录：{exc.strerror or exc}") from exc
            else:
                try:
                    os.chmod(current, 0o700)
                except OSError:
                    pass
                continue
        except OSError as exc:
            raise ValueError(f"无法访问备份目录：{exc.strerror or exc}") from exc
        if stat.S_ISLNK(st.st_mode):
            raise ValueError("备份目录不安全：包含符号链接")
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError("备份目录不可用")
    return current


def _read_backup_entries(backup_dir: str) -> List[Dict[str, Any]]:
    """读取备份目录内的 .bak 普通文件（不跟随符号链接），最新在前。"""
    entries: List[Dict[str, Any]] = []
    try:
        names = os.listdir(backup_dir)
    except OSError:
        return []
    for name in names:
        if not name.lower().endswith(".bak"):
            continue
        backup_id = name[:-4]
        try:
            _validate_backup_id(backup_id)
        except ValueError:
            continue
        full = os.path.join(backup_dir, name)
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):  # 跳过符号链接 / 目录 / 特殊文件
            continue
        entries.append(
            {
                "id": backup_id,
                "created_at": int(st.st_mtime),
                "size_bytes": int(st.st_size),
            }
        )
    entries.sort(key=lambda entry: (entry["created_at"], entry["id"]), reverse=True)
    return entries


def _safe_backup_entries(
    mods_root: Any, game_id: str, config_id: str
) -> List[Dict[str, Any]]:
    """宽松版备份列表：mods_root 为空 / 备份目录不安全时按「没有备份」处理。"""
    if not mods_root:
        return []
    try:
        backup_dir = _find_existing_backup_dir(mods_root, game_id, config_id)
    except ValueError:
        return []
    if backup_dir is None:
        return []
    return _read_backup_entries(backup_dir)


def _count_backups(mods_root: Any, game_id: str, config_id: str) -> int:
    return len(_safe_backup_entries(mods_root, game_id, config_id))


def _select_backup_id(backup_dir: str) -> str:
    """生成 ``UTC时间戳`` 形式的唯一备份 id（微秒精度，碰撞时追加序号）。"""
    base = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    for suffix in range(0, 1000):
        candidate = base if suffix == 0 else f"{base}-{suffix}"
        if not os.path.lexists(os.path.join(backup_dir, candidate + ".bak")):
            return candidate
    raise ValueError("无法生成唯一的备份文件名")


def _prune_backups(backup_dir: str) -> None:
    """只保留最新 MAX_BACKUPS 份备份（删除失败只记日志，不影响当前保存）。"""
    entries = _read_backup_entries(backup_dir)
    for entry in entries[MAX_BACKUPS:]:
        path = os.path.join(backup_dir, str(entry["id"]) + ".bak")
        try:
            os.unlink(path)
        except OSError:
            logger.warning("清理旧配置备份失败：%s", path, exc_info=True)


def _create_backup(
    full: str, mods_root: Any, game_id: str, config_id: str
) -> Optional[str]:
    """备份 full 的当前内容；full 已不存在时返回 None（不创建备份）。

    备份文件 0600、目录 0700；成功后裁剪到最近 10 份。任何失败都会抛可读
    ValueError，调用方应在写原文件前中止。
    """
    try:
        st = os.lstat(full)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ValueError(f"读取当前配置失败：{exc.strerror or exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError("配置路径包含符号链接，拒绝备份")
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("配置不是普通文件，无法备份")
    if st.st_size > MAX_CONFIG_BYTES:
        raise ValueError("现有配置超过 1MB 上限，无法备份")
    try:
        data, _st = _read_limited_bytes(full, "当前配置")
    except FileNotFoundError:
        return None
    except ValueError as exc:
        raise ValueError(f"备份当前配置失败：{exc}") from exc

    try:
        backup_dir = _ensure_backup_dir(mods_root, game_id, config_id)
    except ValueError as exc:
        raise ValueError(f"备份当前配置失败：{exc}") from exc
    backup_id = _select_backup_id(backup_dir)
    backup_path = os.path.join(backup_dir, backup_id + ".bak")
    try:
        _atomic_write_bytes(backup_path, data, 0o600, label="配置备份")
    except ValueError as exc:
        raise ValueError(f"备份当前配置失败：{exc}") from exc
    _prune_backups(backup_dir)
    return backup_id


# ---------------------------------------------------------------------------
# 配置文本校验
# ---------------------------------------------------------------------------


def _validate_json_text(text: str) -> None:
    payload = text[1:] if text.startswith(_JSON_BOM) else text
    try:
        json.loads(payload)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"JSON 格式无效（第 {exc.lineno} 行，第 {exc.colno} 列）：{exc.msg}"
        ) from exc
    except RecursionError as exc:
        raise ValueError("JSON 格式无效：嵌套层级过深") from exc


def _validate_ini_text(text: str, fmt: str) -> None:
    """BepInEx cfg / INI 基本校验：非空，且每行是 section、key=value 或注释。

    刻意保持宽松：允许 ``[Section]``、``key = value``、值里含 ``=``/``:``、
    ``#`` / ``;`` 注释、空行、无 section 的全局 key、空值；只拒绝明显无法解析
    的垃圾行、未闭合 / 空 section、缺少键名的行。不会重写或规范化文本。
    """
    content = text[1:] if text.startswith(_JSON_BOM) else text
    has_content = False
    for line_no, raw_line in enumerate(content.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#") or line.startswith(";"):
            has_content = True
            continue
        if line.startswith("["):
            if not line.endswith("]"):
                raise ValueError(
                    f"{fmt.upper()} 配置第 {line_no} 行 section 缺少右括号：{line[:80]}"
                )
            section = line[1:-1].strip()
            if not section:
                raise ValueError(f"{fmt.upper()} 配置第 {line_no} 行 section 名称不能为空")
            if "[" in section or "]" in section:
                raise ValueError(
                    f"{fmt.upper()} 配置第 {line_no} 行 section 名称非法：{section[:80]}"
                )
            has_content = True
            continue
        if "=" in line:
            key = line.split("=", 1)[0]
        elif ":" in line:
            key = line.split(":", 1)[0]
        else:
            raise ValueError(
                f"{fmt.upper()} 配置第 {line_no} 行不是合法的 section 或 key = value："
                f"{line[:80]}"
            )
        if not key.strip():
            raise ValueError(f"{fmt.upper()} 配置第 {line_no} 行缺少键名：{line[:80]}")
        has_content = True
    if not has_content:
        raise ValueError(f"{fmt.upper()} 配置内容不能为空")


def _validate_config_text(text: Any, fmt: str, name: str = "") -> bytes:
    """按格式校验待保存文本；成功返回 UTF-8 字节，失败抛可读 ValueError。"""
    if not isinstance(text, str):
        raise ValueError("配置内容必须是文本字符串")
    try:
        data = text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("配置内容包含无法编码为 UTF-8 的字符") from exc
    if "\x00" in text or b"\x00" in data:
        raise ValueError("配置内容不允许包含 NUL 字符")
    if len(data) > MAX_CONFIG_BYTES:
        raise ValueError("配置内容超过 1MB 上限")
    if fmt == "json":
        _validate_json_text(text)
    elif fmt in ("cfg", "ini"):
        _validate_ini_text(text, fmt)
    elif fmt in ("toml", "yaml", "text"):
        pass  # 仅基础文本校验（UTF-8 / 大小 / NUL），不做完整语法解析
    else:
        raise ValueError(f"不支持的配置格式：{fmt or '未知'}")
    return data


# ---------------------------------------------------------------------------
# 候选配置枚举（只走已知位置）
# ---------------------------------------------------------------------------


def _known_subdir(
    root: str,
    parts: Tuple[str, ...],
    warn: Optional[Callable[[str], None]],
) -> Optional[str]:
    """按精确名字逐级解析已知子目录；任一组件是符号链接则警告并放弃。"""
    current = root
    for part in parts:
        current = os.path.join(current, part)
        try:
            st = os.lstat(current)
        except OSError:
            return None
        if stat.S_ISLNK(st.st_mode):
            _emit_warn(warn, f"已跳过符号链接目录：{_rel_posix(root, current)}")
            return None
        if not stat.S_ISDIR(st.st_mode):
            return None
    return current


def _iter_bepinex_specs(
    root: str, warn: Optional[Callable[[str], None]]
) -> List[_Candidate]:
    base = _known_subdir(root, ("BepInEx", "config"), warn)
    if base is None:
        return []
    specs: List[_Candidate] = []
    scanned_dirs = 0

    def _on_error(exc: OSError) -> None:
        _emit_warn(warn, f"无法访问 BepInEx/config 子目录：{getattr(exc, 'filename', '') or exc}")

    for dirpath, dirnames, filenames in os.walk(
        base, topdown=True, onerror=_on_error, followlinks=False
    ):
        scanned_dirs += 1
        if scanned_dirs > MAX_BEPINEX_SCAN_DIRS:
            _emit_warn(
                warn,
                f"BepInEx/config 子目录过多，已停止扫描（最多 {MAX_BEPINEX_SCAN_DIRS} 个目录）",
            )
            break
        kept: List[str] = []
        for dirname in sorted(dirnames):
            full = os.path.join(dirpath, dirname)
            if dirname.startswith("."):
                continue
            try:
                st = os.lstat(full)
            except OSError:
                continue
            if stat.S_ISLNK(st.st_mode):
                _emit_warn(warn, f"已跳过符号链接目录：{_rel_posix(root, full)}")
                continue
            if not stat.S_ISDIR(st.st_mode):
                continue
            kept.append(dirname)
        dirnames[:] = kept
        for filename in sorted(filenames):
            if filename.startswith("."):
                continue
            fmt = _format_for_ext(filename)
            if fmt is None or os.path.splitext(filename)[1].lower() not in _BEPINEX_EXTENSIONS:
                continue
            full = os.path.join(dirpath, filename)
            specs.append(
                _Candidate(
                    relpath=_rel_posix(root, full),
                    name=_rel_posix(base, full),
                    format=fmt,
                    scope="game",
                    mod_id="",
                    mod_name="",
                    category="bepinex",
                )
            )
            if len(specs) >= MAX_BEPINEX_CATALOG:
                _emit_warn(
                    warn,
                    f"BepInEx/config 配置文件过多，仅扫描前 {MAX_BEPINEX_CATALOG} 个",
                )
                return specs
    return specs


def _iter_smapi_specs(
    root: str, warn: Optional[Callable[[str], None]]
) -> List[_Candidate]:
    mods_dir = _known_subdir(root, ("Mods",), warn)
    if mods_dir is None:
        return []
    specs: List[_Candidate] = []
    try:
        entries = sorted(os.scandir(mods_dir), key=lambda entry: entry.name)
    except OSError as exc:
        _emit_warn(warn, f"无法读取 Mods 目录：{exc.strerror or exc}")
        return specs
    mod_dirs = 0
    for entry in entries:
        if entry.name.startswith("."):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode):
            _emit_warn(warn, f"已跳过符号链接目录：{_rel_posix(root, entry.path)}")
            continue
        if not stat.S_ISDIR(st.st_mode):
            continue
        mod_dirs += 1
        if mod_dirs > MAX_SMAPI_MOD_DIRS:
            _emit_warn(
                warn,
                f"Mods 目录下子目录过多，已停止扫描（最多 {MAX_SMAPI_MOD_DIRS} 个）",
            )
            return specs
        try:
            children = sorted(os.scandir(entry.path), key=lambda child: child.name)
        except OSError as exc:
            _emit_warn(warn, f"无法读取 Mod 目录 {entry.name}：{exc.strerror or exc}")
            continue
        for child in children:
            if child.name.startswith("."):
                continue
            lower = child.name.lower()
            if not (lower.startswith("config") and lower.endswith(".json")):
                continue
            try:
                cst = child.stat(follow_symlinks=False)
            except OSError:
                continue
            if stat.S_ISDIR(cst.st_mode):
                continue
            specs.append(
                _Candidate(
                    relpath=_rel_posix(root, child.path),
                    name=f"{entry.name}/{child.name}",
                    format="json",
                    scope="mod",
                    mod_id=entry.name,
                    mod_name=entry.name,
                    category="smapi",
                )
            )
            if len(specs) >= MAX_SMAPI_CATALOG:
                _emit_warn(warn, f"Mods 下的配置文件过多，仅扫描前 {MAX_SMAPI_CATALOG} 个")
                return specs
    return specs


def _iter_melon_specs(
    root: str, warn: Optional[Callable[[str], None]]
) -> List[_Candidate]:
    specs: List[_Candidate] = []
    user_cfg = os.path.join(root, "UserData", "MelonPreferences.cfg")
    if os.path.lexists(user_cfg):
        specs.append(
            _Candidate(
                relpath="UserData/MelonPreferences.cfg",
                name="MelonPreferences.cfg",
                format="cfg",
                scope="game",
                mod_id="",
                mod_name="",
                category="melon",
            )
        )
    prefs_dir = _known_subdir(root, ("MelonLoader", "Preferences"), warn)
    if prefs_dir is None:
        return specs
    try:
        entries = sorted(os.scandir(prefs_dir), key=lambda entry: entry.name)
    except OSError as exc:
        _emit_warn(warn, f"无法读取 MelonLoader/Preferences：{exc.strerror or exc}")
        return specs
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if os.path.splitext(entry.name)[1].lower() != ".cfg":
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        specs.append(
            _Candidate(
                relpath=_rel_posix(root, entry.path),
                name=f"MelonLoader/Preferences/{entry.name}",
                format="cfg",
                scope="game",
                mod_id="",
                mod_name="",
                category="melon",
            )
        )
        if len(specs) >= MAX_MELON_CATALOG:
            _emit_warn(warn, f"MelonLoader 配置文件过多，仅扫描前 {MAX_MELON_CATALOG} 个")
            return specs
    return specs


def _iter_skse_specs(
    root: str, warn: Optional[Callable[[str], None]]
) -> List[_Candidate]:
    plugins_dir = _known_subdir(root, ("Data", "SKSE", "Plugins"), warn)
    if plugins_dir is None:
        return []
    specs: List[_Candidate] = []
    try:
        entries = sorted(os.scandir(plugins_dir), key=lambda entry: entry.name)
    except OSError as exc:
        _emit_warn(warn, f"无法读取 Data/SKSE/Plugins：{exc.strerror or exc}")
        return specs
    for entry in entries:
        if entry.name.startswith("."):
            continue
        ext = os.path.splitext(entry.name)[1].lower()
        if ext not in _SKSE_EXTENSIONS:
            continue
        fmt = _EXTENSION_FORMATS.get(ext)
        if fmt is None:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISDIR(st.st_mode):
            continue
        specs.append(
            _Candidate(
                relpath=_rel_posix(root, entry.path),
                name=f"Data/SKSE/Plugins/{entry.name}",
                format=fmt,
                scope="game",
                mod_id="",
                mod_name="",
                category="skse",
            )
        )
        if len(specs) >= MAX_SKSE_CATALOG:
            _emit_warn(warn, f"Data/SKSE/Plugins 配置文件过多，仅扫描前 {MAX_SKSE_CATALOG} 个")
            return specs
    return specs


def _iter_reshade_specs(
    root: str, warn: Optional[Callable[[str], None]]
) -> List[_Candidate]:
    """只认 game_root 顶层的 ReShade.ini；不扫 reshade-shaders 等目录。"""
    try:
        names = sorted(os.listdir(root))
    except OSError:
        return []
    for name in names:
        if name.startswith(".") or name.lower() != "reshade.ini":
            continue
        return [
            _Candidate(
                relpath=name,
                name=name,
                format="ini",
                scope="game",
                mod_id="",
                mod_name="",
                category="reshade",
            )
        ]
    return []


def _iter_candidate_specs(
    root: str, warn: Optional[Callable[[str], None]] = None
) -> List[_Candidate]:
    """按固定顺序枚举所有候选配置（未校验内容；只走已知位置）。"""
    specs: List[_Candidate] = []
    specs.extend(_iter_bepinex_specs(root, warn))
    specs.extend(_iter_smapi_specs(root, warn))
    specs.extend(_iter_melon_specs(root, warn))
    specs.extend(_iter_skse_specs(root, warn))
    specs.extend(_iter_reshade_specs(root, warn))
    return specs


# ---------------------------------------------------------------------------
# item 构造 / 定位
# ---------------------------------------------------------------------------


def _build_item(
    cand: _Candidate,
    root: str,
    mods_root: Any,
    game_id: str,
    st: os.stat_result,
) -> Dict[str, Any]:
    cid = _config_id(cand.relpath)
    return {
        "id": cid,
        "name": cand.name,
        "path": cand.relpath,
        "format": cand.format,
        "size_bytes": int(st.st_size),
        "mtime": int(st.st_mtime),
        "scope": cand.scope,
        "mod_id": cand.mod_id,
        "mod_name": cand.mod_name,
        "backup_count": _count_backups(mods_root, game_id, cid),
        "editable": True,
    }


def _locate_candidate(root: str, config_id: str) -> Optional[_Candidate]:
    """按 id 在已知位置候选中定位；不接受调用方给路径。"""
    for cand in _iter_candidate_specs(root):
        if _config_id(cand.relpath) == config_id:
            return cand
    return None


def _discover_unlocked(
    root: str, mods_root: Any, game_id: str
) -> Dict[str, Any]:
    warnings = _Warnings()
    items: List[Dict[str, Any]] = []
    seen: set = set()
    bepinex_count = 0
    bepinex_capped = False
    for cand in _iter_candidate_specs(root, warnings.add):
        if cand.relpath in seen:
            continue
        if cand.category == "bepinex" and bepinex_count >= MAX_BEPINEX_CONFIGS:
            if not bepinex_capped:
                warnings.add(
                    f"BepInEx/config 下的配置文件超过 {MAX_BEPINEX_CONFIGS} 个，"
                    f"仅显示前 {MAX_BEPINEX_CONFIGS} 个"
                )
                bepinex_capped = True
            continue
        full, st, reason = _probe_file(root, cand.relpath)
        if reason == "missing":
            continue
        if reason == "symlink":
            warnings.add(f"已跳过符号链接配置：{cand.relpath}")
            continue
        if reason == "outside":
            warnings.add(f"已跳过越界配置：{cand.relpath}")
            continue
        if reason == "not-regular":
            warnings.add(f"已跳过非普通文件配置：{cand.relpath}")
            continue
        if reason:
            warnings.add(f"无法访问配置：{cand.relpath}")
            continue
        if st.st_size > MAX_CONFIG_BYTES:
            warnings.add(f"已跳过超过 1MB 的配置：{cand.relpath}")
            continue
        try:
            data, fst = _read_limited_bytes(full, "配置")
        except FileNotFoundError:
            continue
        except ValueError as exc:
            warnings.add(f"已跳过配置 {cand.relpath}：{exc}")
            continue
        if b"\x00" in data:
            warnings.add(f"已跳过二进制配置：{cand.relpath}")
            continue
        try:
            _decode_text(data, "配置")
        except ValueError:
            warnings.add(f"已跳过非 UTF-8 文本配置：{cand.relpath}")
            continue
        seen.add(cand.relpath)
        items.append(_build_item(cand, root, mods_root, game_id, fst))
        if cand.category == "bepinex":
            bepinex_count += 1
    items.sort(key=lambda item: item["path"])
    return {"items": items, "warnings": warnings.items}


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------


def discover_configs(game_root: Any, mods_root: Any = "", game_id: Any = "") -> Dict[str, Any]:
    """发现 ``game_root`` 内已知位置的可编辑配置。

    返回 ``{"items": [...], "warnings": [...]}``；item 字段见模块文档 / 需求。
    只扫描已知位置，跳过符号链接、隐藏目录/文件、二进制 / 非 UTF-8、超过 1MB 的
    文件；BepInEx/config 最多展示前 200 个。``mods_root`` 仅用于统计 backup_count
    （为空时按 0 处理）。
    """
    with _CONFIG_LOCK:
        root = _normalize_game_root(game_root)
        gid = _validate_game_id(game_id)
        return _discover_unlocked(root, mods_root, gid)


def read_config(
    game_root: Any, mods_root: Any, game_id: Any, config_id: Any
) -> Dict[str, Any]:
    """按 id 读取配置文本与备份列表；返回 ``{"item", "text", "backups"}``。"""
    with _CONFIG_LOCK:
        root = _normalize_game_root(game_root)
        gid = _validate_game_id(game_id)
        cid = _validate_config_id(config_id)
        cand = _locate_candidate(root, cid)
        if cand is None:
            raise ValueError("配置不存在或已被删除")
        full, st, reason = _probe_file(root, cand.relpath)
        if reason == "symlink":
            raise ValueError("配置路径包含符号链接，拒绝读取")
        if reason == "outside":
            raise ValueError("配置路径越界，拒绝读取")
        if reason == "not-regular":
            raise ValueError("配置不是普通文件，无法读取")
        if reason == "unreadable":
            raise ValueError("无法访问配置，读取失败")
        if reason or st is None:
            raise ValueError("配置不存在或已被删除")
        if st.st_size > MAX_CONFIG_BYTES:
            raise ValueError("配置超过 1MB 上限")
        try:
            data, fst = _read_limited_bytes(full, "配置")
        except FileNotFoundError as exc:
            raise ValueError("配置不存在或已被删除") from exc
        text = _decode_text(data, "配置")
        item = _build_item(cand, root, mods_root, gid, fst)
        backups = _safe_backup_entries(mods_root, gid, cid)
        return {"item": item, "text": text, "backups": backups}


def save_config(
    game_root: Any,
    mods_root: Any,
    game_id: Any,
    config_id: Any,
    text: Any,
) -> Dict[str, Any]:
    """校验并原子保存配置（保存前备份原内容）。

    返回 ``{"config", "backup_id", "backup_created", "message"}``。
    """
    with _CONFIG_LOCK:
        root = _normalize_game_root(game_root)
        gid = _validate_game_id(game_id)
        cid = _validate_config_id(config_id)
        cand = _locate_candidate(root, cid)
        if cand is None:
            raise ValueError("配置不存在或不可编辑")
        data = _validate_config_text(text, cand.format, cand.name)
        full, st, reason = _probe_file(root, cand.relpath)
        if reason == "missing":
            full = os.path.join(root, *cand.relpath.split("/"))
            st = None
        elif reason == "symlink":
            raise ValueError("配置路径包含符号链接，拒绝保存")
        elif reason == "outside":
            raise ValueError("配置路径越界，拒绝保存")
        elif reason == "not-regular":
            raise ValueError("配置不是普通文件，无法保存")
        elif reason == "unreadable":
            raise ValueError("无法访问配置，保存已取消")
        elif st is not None and st.st_size > MAX_CONFIG_BYTES:
            raise ValueError("现有配置超过 1MB 上限，无法备份并保存")
        parent = os.path.dirname(full) or "."
        if not os.path.isdir(parent) or os.path.islink(parent):
            raise ValueError("配置所在目录不存在或不安全，无法保存")

        mode = stat.S_IMODE(st.st_mode) if st is not None else 0o644
        backup_id = ""
        if st is not None:
            backup_id = _create_backup(full, mods_root, gid, cid) or ""
        _atomic_write_bytes(full, data, mode, label="配置")
        try:
            fst = os.lstat(full)
        except OSError as exc:
            raise ValueError("配置已写入但无法读取状态") from exc
        item = _build_item(cand, root, mods_root, gid, fst)
        message = f"已保存配置「{cand.name}」"
        if backup_id:
            message += "，已备份原内容"
        return {
            "config": item,
            "backup_id": backup_id,
            "backup_created": bool(backup_id),
            "message": message,
        }


def restore_backup(
    game_root: Any,
    mods_root: Any,
    game_id: Any,
    config_id: Any,
    backup_id: Any = "",
) -> Dict[str, Any]:
    """把指定备份（空 = 最新）写回配置；写回前先备份当前内容。

    返回 ``{"config", "restored_from", "backup_created", "message"}``。
    """
    with _CONFIG_LOCK:
        root = _normalize_game_root(game_root)
        gid = _validate_game_id(game_id)
        cid = _validate_config_id(config_id)
        cand = _locate_candidate(root, cid)
        if cand is None:
            raise ValueError("配置不存在或已被删除，无法恢复备份")

        requested = str(backup_id or "").strip()
        if requested.lower().endswith(".bak"):
            requested = requested[:-4]
        if requested:
            bid = _validate_backup_id(requested)
        else:
            entries = _safe_backup_entries(mods_root, gid, cid)
            if not entries:
                raise ValueError("没有可恢复的配置备份")
            bid = str(entries[0]["id"])

        backup_dir = _find_existing_backup_dir(mods_root, gid, cid)
        if backup_dir is None:
            raise ValueError("没有可恢复的配置备份")
        backup_full, _bst, backup_reason = _probe_file(backup_dir, bid + ".bak")
        if backup_reason == "missing":
            raise ValueError(f"备份不存在或已被清理：{bid}")
        if backup_reason == "symlink":
            raise ValueError("备份文件是符号链接，拒绝恢复")
        if backup_reason == "outside":
            raise ValueError("备份路径越界，拒绝恢复")
        if backup_reason == "not-regular":
            raise ValueError("备份文件不是普通文件，拒绝恢复")
        if backup_reason or backup_full is None:
            raise ValueError("无法读取备份文件")
        try:
            backup_data, _ = _read_limited_bytes(backup_full, "备份")
        except FileNotFoundError as exc:
            raise ValueError(f"备份不存在或已被清理：{bid}") from exc
        if b"\x00" in backup_data:
            raise ValueError("备份文件包含 NUL 字符，无法恢复")
        _decode_text(backup_data, "备份")

        full, st, reason = _probe_file(root, cand.relpath)
        if reason == "missing":
            full = os.path.join(root, *cand.relpath.split("/"))
            st = None
        elif reason == "symlink":
            raise ValueError("配置路径包含符号链接，拒绝恢复")
        elif reason == "outside":
            raise ValueError("配置路径越界，拒绝恢复")
        elif reason == "not-regular":
            raise ValueError("配置不是普通文件，无法恢复")
        elif reason == "unreadable":
            raise ValueError("无法访问当前配置，恢复已取消")
        elif st is not None and st.st_size > MAX_CONFIG_BYTES:
            raise ValueError("当前配置超过 1MB 上限，无法先备份后恢复")
        parent = os.path.dirname(full) or "."
        if not os.path.isdir(parent) or os.path.islink(parent):
            raise ValueError("配置所在目录不存在或不安全，无法恢复")

        mode = stat.S_IMODE(st.st_mode) if st is not None else 0o644
        backup_created = False
        if st is not None:
            backup_created = bool(_create_backup(full, mods_root, gid, cid))
        _atomic_write_bytes(full, backup_data, mode, label="配置")
        try:
            fst = os.lstat(full)
        except OSError as exc:
            raise ValueError("配置已恢复但无法读取状态") from exc
        item = _build_item(cand, root, mods_root, gid, fst)
        message = f"已从备份恢复配置「{cand.name}」"
        if backup_created:
            message += "，恢复前已备份当前内容"
        return {
            "config": item,
            "restored_from": bid,
            "backup_created": backup_created,
            "message": message,
        }


def list_backups(
    game_root: Any, mods_root: Any, game_id: Any, config_id: Any
) -> Dict[str, Any]:
    """列出配置备份（最新在前），返回 ``{"backups": [...], "message"}``。

    只读；不要求配置当前仍然存在（便于排查 / 恢复场景）。备份目录不安全或不存在
    时按无备份处理；备份条目只包含普通 .bak 文件，符号链接会被忽略。
    """
    with _CONFIG_LOCK:
        _normalize_game_root(game_root)
        gid = _validate_game_id(game_id)
        cid = _validate_config_id(config_id)
        entries = _safe_backup_entries(mods_root, gid, cid)
        message = f"共 {len(entries)} 个配置备份" if entries else "暂无配置备份"
        return {"backups": entries, "message": message}
