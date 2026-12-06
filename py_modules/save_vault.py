"""云存档版本中心 Save Vault：本地快照索引、保留策略与恢复计划。

本模块只做**纯本地**元数据管理，不导入 Decky 运行时、不发起网络请求、
不复制/写入任何存档文件；恢复计划只做只读校验，由调用方决定真正落盘。

存储文件：``<root>/save_vault.json``

- 目录 0700、文件 0600（新建/写入时收紧权限）；
- 原子写入：同目录 ``mkstemp`` + ``fsync`` + ``os.replace``，
  写失败不会留下截断的 ``save_vault.json``；
- 进程内 ``RLock`` 串行化「读 - 改 - 写」，避免并发请求互相覆盖；
- 文件损坏 / 结构非法时回退为空索引，不阻塞插件启动；
- 单个游戏最多保留 200 个快照（``MAX_SNAPSHOTS_PER_GAME``），
  超出时由 ``add_snapshot`` 淘汰最旧快照，防止索引无限膨胀。

数据结构::

    {
      "version": 1,
      "games": {
        "<game_id>": {
          "snapshots": [
            {
              "id": "<uuid hex>",
              "created_at": 1760000000,       # 秒级时间戳
              "reason": "manual",             # 触发原因（manual / auto_upload / restore ...）
              "source": "local",              # 存档来源（local / tianyi / baidu ...）
              "size_bytes": 123,
              "manifest": {...},              # 可选，调用方自定义 JSON
              "files": [
                {"path": "saves/slot1.dat", "size_bytes": 123, "sha256": "..."}
              ]
            }
          ]
        }
      }
    }

快照内文件路径必须是**相对路径**：拒绝绝对路径、``..`` 段、NUL/控制字符；
恢复时还会把目标路径与 ``allowed_roots`` / ``target_root`` 做真实路径包含校验，
并拒绝符号链接逃逸。

主要 API：

- :func:`add_snapshot` / :func:`list_snapshots` / :func:`get_snapshot`
- :func:`prune` / :func:`delete_snapshot`
- :func:`build_restore_plan`
- 底层工具：:func:`store_path` / :func:`load_store` / :func:`save_store`
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
import threading
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

STORAGE_FILENAME = "save_vault.json"
STORE_VERSION = 1

# 单游戏快照硬上限：add_snapshot 超出时淘汰最旧快照。
MAX_SNAPSHOTS_PER_GAME = 200
# 单快照文件条目上限：防止异常调用把索引撑爆。
MAX_FILES_PER_SNAPSHOT = 5000

MAX_GAME_ID_LENGTH = 160
MAX_REASON_LENGTH = 80
MAX_SOURCE_LENGTH = 40
MAX_SNAPSHOT_ID_LENGTH = 128
MAX_PATH_LENGTH = 1024

# 默认保留策略参数。
DEFAULT_KEEP = 10
DEFAULT_MAX_AGE_DAYS = 30

# 自动计算 sha256 的体积上限；超过时只记录调用方提供的哈希（或空串），
# 避免为几百 MB 的存档做无意义的同步全量读取。
MAX_HASH_BYTES = 64 * 1024 * 1024

_DAY_SECONDS = 86400
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_LOCK = threading.RLock()

DEFAULT_REASON = "manual"
DEFAULT_SOURCE = "local"

__all__ = [
    "STORAGE_FILENAME",
    "STORE_VERSION",
    "MAX_SNAPSHOTS_PER_GAME",
    "MAX_FILES_PER_SNAPSHOT",
    "DEFAULT_KEEP",
    "DEFAULT_MAX_AGE_DAYS",
    "store_path",
    "load_store",
    "save_store",
    "add_snapshot",
    "list_snapshots",
    "get_snapshot",
    "prune",
    "build_restore_plan",
    "delete_snapshot",
]


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _now() -> int:
    return int(time.time())


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _coerce_timestamp(value: Any, default: int) -> int:
    """把 int/float/日期字符串/datetime 统一成秒级时间戳（非法值抛 ValueError）。"""
    if value is None:
        return max(0, int(default))
    if isinstance(value, datetime):
        try:
            return max(0, int(value.timestamp()))
        except (OverflowError, OSError, ValueError) as exc:
            raise ValueError(f"now 不是合法时间: {value!r}") from exc
    if isinstance(value, bool):
        raise ValueError(f"now 不是合法时间: {value!r}")
    try:
        return max(0, int(float(value)))
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"now 不是合法时间: {value!r}") from exc


def _clean_text(value: Any, limit: int, default: str = "") -> str:
    """去控制字符、合并首尾空白并截断；空串回退 default。"""
    if value is None:
        return default
    text = _CONTROL_RE.sub("", str(value)).strip()
    return text[: max(0, int(limit))] if text else default


def _clean_stored_game_id(value: Any) -> str:
    """读取旧索引时的宽松 game_id 清洗（不做严格校验）。"""
    text = _CONTROL_RE.sub("", str(value if value is not None else "")).strip()
    return text[:MAX_GAME_ID_LENGTH]


def _validate_game_id(value: Any) -> str:
    """新增/恢复计划入口的严格 game_id 校验；返回清洗后的值。

    正常 game_id 来自目录 CSV / 短链 ID（数字、``game-1`` 等）；这里额外拒绝
    形似路径的取值，避免调用方把 game_id 直接当文件名拼接时产生逃逸。
    """
    game_id = _clean_stored_game_id(value)
    if not game_id:
        raise ValueError("game_id 不能为空")
    slash_normalized = game_id.replace("\\", "/")
    if slash_normalized.startswith("/") or slash_normalized.startswith("~"):
        raise ValueError(f"game_id 不能是绝对路径: {game_id!r}")
    if _WINDOWS_DRIVE_RE.match(game_id):
        raise ValueError(f"game_id 不能是绝对路径: {game_id!r}")
    if ".." in slash_normalized.split("/"):
        raise ValueError(f"game_id 不能包含 '..': {game_id!r}")
    return game_id


def _resolve_root(root: Any) -> str:
    """把调用方的 root 统一成真实目录路径；空值/文件路径直接拒绝。"""
    if isinstance(root, bytes):
        raw = os.fsdecode(root)
    elif isinstance(root, os.PathLike):
        raw = os.fspath(root)
        if isinstance(raw, bytes):
            raw = os.fsdecode(raw)
    elif root is None:
        raw = ""
    else:
        raw = str(root)
    text = str(raw or "").strip()
    if not text:
        raise ValueError("root 不能为空")
    resolved = os.path.realpath(os.path.expanduser(text))
    if not resolved:
        raise ValueError(f"root 非法: {text!r}")
    if os.path.exists(resolved) and not os.path.isdir(resolved):
        raise ValueError(f"root 不是目录: {resolved}")
    return resolved


def _is_within(path: str, root: str) -> bool:
    """判断 path 是否位于 root 内（按真实路径比较）。"""
    if not path or not root:
        return False
    try:
        real_path = os.path.realpath(path)
        real_root = os.path.realpath(root)
        return os.path.commonpath([real_path, real_root]) == real_root
    except (OSError, ValueError):
        return False


def _chmod_private(path: str, mode: int) -> None:
    """尽力收紧权限；不支持 chmod 的文件系统（如部分 Windows）忽略失败。"""
    try:
        os.chmod(path, mode)
    except OSError:
        pass


def _atomic_replace(source: str, target: str) -> None:
    """os.replace 的薄封装，便于测试注入「写盘失败」场景。"""
    os.replace(source, target)


def store_path(root: Any) -> str:
    """返回 ``<root>/save_vault.json`` 的真实路径。"""
    return os.path.join(_resolve_root(root), STORAGE_FILENAME)


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "games": {}}


# ---------------------------------------------------------------------------
# 存储：读取 / 原子写入
# ---------------------------------------------------------------------------


def _normalize_stored_path(value: Any) -> str:
    """读取旧索引时的宽松路径清洗：保留内容，不做安全校验（恢复时再严格校验）。"""
    if value is None:
        return ""
    try:
        text = os.fsdecode(value) if isinstance(value, bytes) else str(value)
    except Exception:
        return ""
    return _CONTROL_RE.sub("", text).strip()[:MAX_PATH_LENGTH]


def _normalize_stored_files(raw_files: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_files, (list, tuple)):
        return []
    files: List[Dict[str, Any]] = []
    for item in list(raw_files)[:MAX_FILES_PER_SNAPSHOT]:
        if not isinstance(item, Mapping):
            continue
        path = _normalize_stored_path(item.get("path"))
        if not path:
            continue
        files.append(
            {
                "path": path,
                "size_bytes": max(0, _safe_int(item.get("size_bytes"), 0)),
                "sha256": _clean_text(item.get("sha256"), 128),
            }
        )
    return files


def _normalize_snapshot(raw: Any) -> Optional[Dict[str, Any]]:
    """把旧索引中的单条快照规范化为当前结构；结构非法返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    snapshot_id = _clean_text(raw.get("id"), MAX_SNAPSHOT_ID_LENGTH)
    if not snapshot_id:
        return None
    files = _normalize_stored_files(raw.get("files"))
    size_bytes = max(0, _safe_int(raw.get("size_bytes"), 0))
    if size_bytes <= 0 and files:
        size_bytes = sum(int(item.get("size_bytes") or 0) for item in files)
    snapshot: Dict[str, Any] = {
        "id": snapshot_id,
        "created_at": max(0, _safe_int(raw.get("created_at"), 0)),
        "reason": _clean_text(raw.get("reason"), MAX_REASON_LENGTH, DEFAULT_REASON),
        "source": _clean_text(raw.get("source"), MAX_SOURCE_LENGTH, DEFAULT_SOURCE),
        "size_bytes": size_bytes,
        "files": files,
    }
    manifest = raw.get("manifest")
    if isinstance(manifest, Mapping):
        snapshot["manifest"] = copy.deepcopy(dict(manifest))
    return snapshot


def _normalize_snapshots(raw_snapshots: Any) -> List[Dict[str, Any]]:
    if not isinstance(raw_snapshots, (list, tuple)):
        return []
    snapshots: List[Dict[str, Any]] = []
    seen_ids = set()
    for item in raw_snapshots:
        snapshot = _normalize_snapshot(item)
        if snapshot is None or snapshot["id"] in seen_ids:
            continue
        seen_ids.add(snapshot["id"])
        snapshots.append(snapshot)
        if len(snapshots) >= MAX_SNAPSHOTS_PER_GAME:
            break
    return snapshots


def load_store(root: Any) -> Dict[str, Any]:
    """读取索引；不存在 / 损坏 / 结构非法时回退为空 store。

    返回结构总是 ``{"version": 1, "games": {...}}``：
    单条坏记录被丢弃，好记录保留，不阻塞游戏库刷新。
    """
    with _LOCK:
        target = store_path(root)
        if not os.path.isfile(target):
            return _empty_store()
        try:
            with open(target, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except Exception:
            # 损坏文件不做原地改写；下次写入时由原子替换覆盖。
            return _empty_store()
        if not isinstance(data, Mapping):
            return _empty_store()
        raw_games = data.get("games")
        if not isinstance(raw_games, Mapping):
            return _empty_store()
        games: Dict[str, Dict[str, Any]] = {}
        for raw_game_id, raw_game in raw_games.items():
            game_id = _clean_stored_game_id(raw_game_id)
            if not game_id or not isinstance(raw_game, Mapping):
                continue
            snapshots = _normalize_snapshots(raw_game.get("snapshots"))
            if not snapshots:
                continue
            games[game_id] = {"snapshots": snapshots}
        return {"version": STORE_VERSION, "games": games}


def save_store(root: Any, store: Dict[str, Any]) -> None:
    """原子写入 0600 索引文件；缺失目录以 0700 创建。写失败时抛出原异常。"""
    with _LOCK:
        target = store_path(root)
        directory = os.path.dirname(target)
        if os.path.exists(directory) and not os.path.isdir(directory):
            raise ValueError(f"存储目录不是目录: {directory}")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # makedirs 的 mode 只对新建目录生效，已有目录也收紧到 0700。
        _chmod_private(directory, 0o700)

        raw_games = store.get("games") if isinstance(store, Mapping) else None
        payload = {
            "version": STORE_VERSION,
            "games": raw_games if isinstance(raw_games, Mapping) else {},
        }
        fd, temp_path = tempfile.mkstemp(prefix=".save_vault_", suffix=".json", dir=directory)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False, separators=(",", ":"))
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(temp_path, 0o600)
            _atomic_replace(temp_path, target)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
            raise
        _chmod_private(target, 0o600)
        # 目录元数据 fsync 为尽力而为，失败不阻断写入（macOS/部分 FS 支持有限）。
        try:
            dir_fd = os.open(directory, os.O_RDONLY)
        except OSError:
            dir_fd = -1
        if dir_fd >= 0:
            try:
                os.fsync(dir_fd)
            except OSError:
                pass
            finally:
                os.close(dir_fd)


# ---------------------------------------------------------------------------
# 快照路径校验
# ---------------------------------------------------------------------------


def _normalize_rel_path(value: Any) -> str:
    """校验并归一化快照内文件相对路径。

    - 拒绝绝对路径（``/``、``C:\\``）与 ``..`` 段；
    - 反斜杠统一为 ``/``，丢弃空段与 ``.`` 段；
    - 拒绝 NUL/控制字符、空路径、超长路径。
    """
    if isinstance(value, bytes):
        text = os.fsdecode(value)
    elif isinstance(value, os.PathLike):
        text = os.fspath(value)
        if isinstance(text, bytes):
            text = os.fsdecode(text)
    elif value is None:
        raise ValueError("快照文件路径不能为空")
    else:
        text = str(value)
    text = str(text or "").strip()
    if not text:
        raise ValueError("快照文件路径不能为空")
    if "\x00" in text:
        raise ValueError(f"快照文件路径含 NUL: {text!r}")
    if len(text) > MAX_PATH_LENGTH:
        raise ValueError("快照文件路径过长")
    if _CONTROL_RE.search(text):
        raise ValueError(f"快照文件路径含控制字符: {text!r}")

    normalized = text.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("~"):
        raise ValueError(f"快照文件路径必须是相对路径: {text!r}")
    if _WINDOWS_DRIVE_RE.match(normalized):
        raise ValueError(f"快照文件路径不能是绝对路径: {text!r}")

    parts: List[str] = []
    for part in normalized.split("/"):
        if part in ("", "."):
            continue
        if part == "..":
            raise ValueError(f"快照文件路径不能包含 '..': {text!r}")
        parts.append(part)
    if not parts:
        raise ValueError(f"快照文件路径非法: {text!r}")
    return "/".join(parts)


def _resolve_rel_under(root: str, rel_path: str) -> str:
    """把相对路径拼到 root 下，并做符号链接逃逸检查（不要求目标存在）。"""
    candidate = os.path.join(root, *rel_path.split("/"))
    if os.path.lexists(candidate) and not _is_within(candidate, root):
        raise ValueError(f"快照文件路径逃逸出 root: {rel_path!r}")
    return candidate


# ---------------------------------------------------------------------------
# 快照条目构建
# ---------------------------------------------------------------------------


def _optional_int(value: Any) -> Optional[int]:
    if value is None or value is False:
        return None
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return None


def _sha256_under(root: str, rel_path: str, size_bytes: int) -> str:
    if size_bytes > MAX_HASH_BYTES:
        return ""
    try:
        candidate = _resolve_rel_under(root, rel_path)
        if not os.path.isfile(candidate):
            return ""
        digest = hashlib.sha256()
        with open(candidate, "rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return ""


def _input_file_entries(root: str, files: Any) -> List[Dict[str, Any]]:
    """把调用方传入的 files 归一化为 ``[{path, size_bytes, sha256}]``。

    支持的输入形态：

    - ``["saves/slot1.dat", ...]``：相对路径，能实际读到时自动补大小/哈希；
    - ``[{"path": "saves/slot1.dat", "size_bytes": 123, "sha256": "..."}, ...]``；
    - ``{"saves/slot1.dat": {"size_bytes": 123}, ...}`` 映射；
    - 单个路径字符串（等价于只含一个文件的清单）。
    """
    items: List[Tuple[Any, Any]] = []
    if isinstance(files, Mapping):
        items = list(files.items())
    elif isinstance(files, (str, bytes, os.PathLike)):
        items = [(files, None)]
    elif files is None:
        raise ValueError("files 不能为空")
    else:
        try:
            items = [(item, None) for item in files]
        except TypeError as exc:
            raise ValueError("files 必须是文件路径列表") from exc
    if not items:
        raise ValueError("files 不能为空")
    if len(items) > MAX_FILES_PER_SNAPSHOT:
        raise ValueError(f"单个快照最多 {MAX_FILES_PER_SNAPSHOT} 个文件")

    entries: List[Dict[str, Any]] = []
    seen_paths = set()
    for raw_path, raw_meta in items:
        if isinstance(raw_path, (tuple, list)) and len(raw_path) == 2:
            # 兼容 ("saves/slot1.dat", {"size_bytes": 123}) 形式。
            raw_path, raw_meta = raw_path[0], raw_path[1]
        meta: Mapping[str, Any] = {}
        if isinstance(raw_meta, Mapping):
            meta = raw_meta
        elif isinstance(raw_meta, (int, float)) and not isinstance(raw_meta, bool):
            meta = {"size_bytes": raw_meta}

        if isinstance(raw_path, Mapping):
            # 兼容 [{"path": ...}, ...] 的写法。
            path_value = (
                raw_path.get("path")
                if raw_path.get("path") is not None
                else raw_path.get("relative_path", raw_path.get("rel_path"))
            )
            if not meta:
                meta = raw_path
        else:
            path_value = raw_path
        rel_path = _normalize_rel_path(path_value)
        if rel_path in seen_paths:
            raise ValueError(f"快照文件路径重复: {rel_path!r}")
        seen_paths.add(rel_path)

        size_bytes = _optional_int(meta.get("size_bytes", meta.get("size")))
        hash_value = meta.get("sha256", meta.get("hash", meta.get("sha256_hash", "")))
        if size_bytes is None or not hash_value:
            candidate = _resolve_rel_under(root, rel_path)
            if size_bytes is None:
                size_bytes = 0
                try:
                    if os.path.isfile(candidate):
                        size_bytes = max(0, int(os.path.getsize(candidate)))
                except OSError:
                    size_bytes = 0
            if not hash_value:
                hash_value = _sha256_under(root, rel_path, size_bytes)
        entries.append(
            {
                "path": rel_path,
                "size_bytes": max(0, _safe_int(size_bytes, 0)),
                "sha256": _clean_text(hash_value, 128),
            }
        )
    return entries


def _normalize_manifest(manifest: Any) -> Optional[Dict[str, Any]]:
    if manifest is None:
        return None
    if not isinstance(manifest, Mapping):
        raise ValueError("manifest 必须是 JSON 对象（dict）")
    try:
        return json.loads(json.dumps(dict(manifest), ensure_ascii=False))
    except (TypeError, ValueError) as exc:
        raise ValueError(f"manifest 必须是可序列化的 JSON 对象: {exc}") from exc


def _sorted_snapshots(snapshots: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """按创建时间倒序（同一秒内后写入的更新）返回快照副本。"""
    indexed = list(enumerate(snapshots))
    indexed.sort(key=lambda item: (-_safe_int(item[1].get("created_at"), 0), -item[0]))
    return [snapshot for _, snapshot in indexed]


# ---------------------------------------------------------------------------
# 公开 API：新增 / 查询 / 删除
# ---------------------------------------------------------------------------


def add_snapshot(
    root: Any,
    game_id: Any,
    files: Any,
    *,
    reason: Any = DEFAULT_REASON,
    source: Any = DEFAULT_SOURCE,
    manifest: Any = None,
    now: Any = None,
) -> Dict[str, Any]:
    """新增一个快照索引；只记录元数据，不复制存档文件。

    :param root: 索引根目录（``<root>/save_vault.json``）。
    :param game_id: 游戏 ID（非空字符串）。
    :param files: 相对路径列表 / ``{"path", "size_bytes", "sha256"}`` 列表 / 路径到元数据的映射。
    :param reason: 触发原因，默认 ``manual``。
    :param source: 来源标记，默认 ``local``。
    :param manifest: 可选自定义 JSON 对象，原样保存。
    :param now: 可选时间戳注入（int/float/datetime），默认当前时间。
    :return: 新增的快照副本（含生成的 ``id``）。
    """
    target_game_id = _validate_game_id(game_id)
    created_at = _coerce_timestamp(now, _now())
    root_dir = _resolve_root(root)
    entries = _input_file_entries(root_dir, files)
    manifest_copy = _normalize_manifest(manifest)
    snapshot: Dict[str, Any] = {
        "id": uuid.uuid4().hex,
        "created_at": created_at,
        "reason": _clean_text(reason, MAX_REASON_LENGTH, DEFAULT_REASON),
        "source": _clean_text(source, MAX_SOURCE_LENGTH, DEFAULT_SOURCE),
        "size_bytes": sum(int(item.get("size_bytes") or 0) for item in entries),
        "files": entries,
    }
    if manifest_copy is not None:
        snapshot["manifest"] = manifest_copy

    with _LOCK:
        store = load_store(root_dir)
        games = store.setdefault("games", {})
        raw_game = games.get(target_game_id)
        if isinstance(raw_game, Mapping):
            snapshots = list(raw_game.get("snapshots") or [])
        else:
            snapshots = []
        snapshots.append(copy.deepcopy(snapshot))
        if len(snapshots) > MAX_SNAPSHOTS_PER_GAME:
            # 硬上限：淘汰最旧快照（按 created_at，同秒按写入顺序）。
            keep_ids = {item["id"] for item in _sorted_snapshots(snapshots)[:MAX_SNAPSHOTS_PER_GAME]}
            snapshots = [item for item in snapshots if item.get("id") in keep_ids]
        games[target_game_id] = {"snapshots": snapshots}
        save_store(root_dir, store)
    return copy.deepcopy(snapshot)


def list_snapshots(root: Any, game_id: Any) -> List[Dict[str, Any]]:
    """返回某游戏的快照列表（新→旧），不存在时返回空列表。"""
    target_game_id = _clean_stored_game_id(game_id)
    if not target_game_id:
        return []
    with _LOCK:
        store = load_store(root)
        raw_game = (store.get("games") or {}).get(target_game_id)
        if not isinstance(raw_game, Mapping):
            return []
        return copy.deepcopy(_sorted_snapshots(list(raw_game.get("snapshots") or [])))


def get_snapshot(root: Any, game_id: Any, snapshot_id: Any) -> Optional[Dict[str, Any]]:
    """按 ID 读取单个快照副本；不存在时返回 None。"""
    target_game_id = _clean_stored_game_id(game_id)
    target_snapshot_id = _clean_text(snapshot_id, MAX_SNAPSHOT_ID_LENGTH)
    if not target_game_id or not target_snapshot_id:
        return None
    with _LOCK:
        store = load_store(root)
        raw_game = (store.get("games") or {}).get(target_game_id)
        if not isinstance(raw_game, Mapping):
            return None
        for snapshot in raw_game.get("snapshots") or []:
            if isinstance(snapshot, Mapping) and snapshot.get("id") == target_snapshot_id:
                return copy.deepcopy(dict(snapshot))
    return None


def delete_snapshot(root: Any, game_id: Any, snapshot_id: Any) -> bool:
    """删除一个快照；返回是否真的删除了记录。

    删除某游戏最后一个快照时一并移除该游戏的空记录，避免索引残留。
    """
    target_game_id = _clean_stored_game_id(game_id)
    target_snapshot_id = _clean_text(snapshot_id, MAX_SNAPSHOT_ID_LENGTH)
    if not target_game_id or not target_snapshot_id:
        return False
    with _LOCK:
        store = load_store(root)
        games = store.setdefault("games", {})
        raw_game = games.get(target_game_id)
        if not isinstance(raw_game, Mapping):
            return False
        snapshots = [item for item in raw_game.get("snapshots") or [] if isinstance(item, Mapping)]
        kept = [item for item in snapshots if item.get("id") != target_snapshot_id]
        if len(kept) == len(snapshots):
            return False
        if kept:
            games[target_game_id] = {"snapshots": kept}
        else:
            games.pop(target_game_id, None)
        save_store(root, store)
        return True


# ---------------------------------------------------------------------------
# 保留策略
# ---------------------------------------------------------------------------


def _day_key(timestamp: int) -> Tuple[int, int, int]:
    return time.localtime(max(0, int(timestamp)))[:3]


def prune(
    root: Any,
    game_id: Any,
    keep: int = DEFAULT_KEEP,
    max_age_days: Optional[int] = DEFAULT_MAX_AGE_DAYS,
    *,
    now: Any = None,
) -> List[str]:
    """执行保留策略，返回被删除的快照 ID（按索引存储顺序，旧→新）。

    保留规则（简化版每日一份）：

    1. 最近 ``keep`` 个快照无条件保留（``keep`` 允许 0）；
    2. 其余快照中，若 ``max_age_days`` 有效（非 None 且 > 0），
       只处理“年龄不超过该天数”的快照，并按**本地日历日**各保留最新一个；
       超出年龄窗口的旧快照全部删除；
    3. ``max_age_days=None`` 或 ``<=0`` 表示不启用年龄窗口，
       所有日历日各保留最新一个。

    ``now`` 仅供测试/调用方注入固定时间；默认当前时间。
    """
    target_game_id = _clean_stored_game_id(game_id)
    if not target_game_id:
        return []
    keep_count = max(0, min(MAX_SNAPSHOTS_PER_GAME, _safe_int(keep, DEFAULT_KEEP)))
    age_window: Optional[int] = None
    if max_age_days is not None:
        days = _safe_int(max_age_days, DEFAULT_MAX_AGE_DAYS)
        if days > 0:
            age_window = days
    now_ts = _coerce_timestamp(now, _now())

    with _LOCK:
        store = load_store(root)
        games = store.setdefault("games", {})
        raw_game = games.get(target_game_id)
        if not isinstance(raw_game, Mapping):
            return []
        snapshots = [item for item in raw_game.get("snapshots") or [] if isinstance(item, Mapping)]
        if not snapshots:
            return []

        ordered = _sorted_snapshots(snapshots)
        protected_ids = {item["id"] for item in ordered[:keep_count]}
        seen_days = {_day_key(_safe_int(item.get("created_at"), 0)) for item in ordered[:keep_count]}

        for snapshot in ordered[keep_count:]:
            created_at = _safe_int(snapshot.get("created_at"), 0)
            if age_window is not None and now_ts - created_at > age_window * _DAY_SECONDS:
                continue
            day = _day_key(created_at)
            if day in seen_days:
                continue
            seen_days.add(day)
            protected_ids.add(snapshot["id"])

        deleted_snapshots = [item for item in snapshots if item.get("id") not in protected_ids]
        kept_snapshots = [item for item in snapshots if item.get("id") in protected_ids]
        if not deleted_snapshots:
            return []
        if kept_snapshots:
            games[target_game_id] = {"snapshots": kept_snapshots}
        else:
            games.pop(target_game_id, None)
        save_store(root, store)
        return [str(item.get("id")) for item in deleted_snapshots]


# ---------------------------------------------------------------------------
# 恢复计划
# ---------------------------------------------------------------------------


def _normalize_allowed_roots(allowed_roots: Any) -> List[str]:
    """把 allowed_roots 归一化为真实路径列表；接受单个字符串或序列。"""
    if allowed_roots is None:
        raise ValueError("allowed_roots 不能为空")
    if isinstance(allowed_roots, (str, bytes, os.PathLike)):
        raw_items: Sequence[Any] = [allowed_roots]
    else:
        try:
            raw_items = list(allowed_roots)
        except TypeError as exc:
            raise ValueError("allowed_roots 必须是路径或路径列表") from exc
    resolved: List[str] = []
    for raw in raw_items:
        if raw is None:
            continue
        try:
            text = os.fsdecode(raw) if isinstance(raw, bytes) else str(raw)
        except Exception:
            continue
        text = text.strip()
        if not text:
            continue
        real = os.path.realpath(os.path.expanduser(text))
        if real and real not in resolved:
            resolved.append(real)
    if not resolved:
        raise ValueError("allowed_roots 不能为空")
    return resolved


def _backup_suggestion(target_path: str, snapshot_id: str) -> str:
    suffix = f".savevault-bak-{snapshot_id[:8]}"
    return f"{target_path}{suffix}"


def build_restore_plan(
    root: Any,
    game_id: Any,
    snapshot_id: Any,
    allowed_roots: Any,
    target_root: Any,
) -> Dict[str, Any]:
    """构建只读恢复计划：校验路径、检测冲突、列出覆盖项与备份建议。

    不创建目录、不写文件、不改索引；仅做路径解析与只读 ``stat``。

    安全校验（失败抛 ``ValueError``）：

    - ``target_root`` 必须位于 ``allowed_roots`` 之一以内；
    - 快照内文件路径必须是安全相对路径（拒绝绝对路径 / ``..``）；
    - 每个目标文件的真实路径必须仍在 ``target_root`` 内（拒绝符号链接逃逸）；
    - 快照不存在 / 参数非法。

    返回结构::

        {
          "game_id", "snapshot_id", "created_at", "reason", "source",
          "target_root", "allowed_roots",
          "files": [{"path", "target_path", "size_bytes", "sha256",
                      "exists", "is_directory", "will_overwrite"}],
          "file_count", "total_size_bytes",
          "conflicts": [已存在的目标路径],
          "overwrites": [将被覆盖的目标路径],
          "backup": [{"path", "backup_to"}],
          "backup_suggestion": 同 backup,
          "requires_backup": bool,
          "valid": bool, "errors": [硬冲突说明],
        }
    """
    target_game_id = _validate_game_id(game_id)
    target_snapshot_id = _clean_text(snapshot_id, MAX_SNAPSHOT_ID_LENGTH)
    if not target_snapshot_id:
        raise ValueError("snapshot_id 不能为空")

    if target_root is None:
        raise ValueError("target_root 不能为空")
    if isinstance(target_root, bytes):
        target_root_text = os.fsdecode(target_root).strip()
    elif isinstance(target_root, os.PathLike):
        target_root_text = os.fspath(target_root)
        if isinstance(target_root_text, bytes):
            target_root_text = os.fsdecode(target_root_text)
        target_root_text = str(target_root_text).strip()
    else:
        target_root_text = str(target_root).strip()
    if not target_root_text:
        raise ValueError("target_root 不能为空")
    target_root_real = os.path.realpath(os.path.expanduser(target_root_text))
    if not target_root_real:
        raise ValueError(f"target_root 非法: {target_root_text!r}")
    if os.path.exists(target_root_real) and not os.path.isdir(target_root_real):
        raise ValueError(f"target_root 不是目录: {target_root_real}")

    allowed_real = _normalize_allowed_roots(allowed_roots)
    if not any(_is_within(target_root_real, allowed) for allowed in allowed_real):
        raise ValueError(f"target_root 不在 allowed_roots 内: {target_root_real}")

    with _LOCK:
        snapshot = get_snapshot(root, target_game_id, target_snapshot_id)
    if snapshot is None:
        raise ValueError(f"快照不存在: {target_game_id}/{target_snapshot_id}")

    files_plan: List[Dict[str, Any]] = []
    conflicts: List[str] = []
    overwrites: List[str] = []
    backups: List[Dict[str, str]] = []
    errors: List[str] = []
    seen_targets = set()
    total_size = 0

    for raw_file in snapshot.get("files") or []:
        if not isinstance(raw_file, Mapping):
            continue
        rel_path = _normalize_rel_path(raw_file.get("path"))
        target_path = os.path.join(target_root_real, *rel_path.split("/"))
        if not _is_within(target_path, target_root_real):
            raise ValueError(f"快照文件路径逃逸出 target_root: {rel_path!r}")

        size_bytes = max(0, _safe_int(raw_file.get("size_bytes"), 0))
        total_size += size_bytes
        exists = os.path.lexists(target_path)
        is_directory = exists and os.path.isdir(target_path)
        will_overwrite = exists and not is_directory

        if exists:
            conflicts.append(target_path)
        if will_overwrite:
            overwrites.append(target_path)
            backups.append(
                {
                    "path": target_path,
                    "backup_to": _backup_suggestion(target_path, target_snapshot_id),
                }
            )
        if is_directory:
            errors.append(f"目标路径已被目录占用: {target_path}")
        if target_path in seen_targets:
            errors.append(f"快照内目标路径重复: {target_path}")
        seen_targets.add(target_path)

        files_plan.append(
            {
                "path": rel_path,
                "target_path": target_path,
                "size_bytes": size_bytes,
                "sha256": _clean_text(raw_file.get("sha256"), 128),
                "exists": exists,
                "is_directory": is_directory,
                "will_overwrite": will_overwrite,
            }
        )

    return {
        "game_id": target_game_id,
        "snapshot_id": str(snapshot.get("id")),
        "created_at": max(0, _safe_int(snapshot.get("created_at"), 0)),
        "reason": _clean_text(snapshot.get("reason"), MAX_REASON_LENGTH, DEFAULT_REASON),
        "source": _clean_text(snapshot.get("source"), MAX_SOURCE_LENGTH, DEFAULT_SOURCE),
        "target_root": target_root_real,
        "allowed_roots": allowed_real,
        "files": files_plan,
        "file_count": len(files_plan),
        "total_size_bytes": total_size,
        "conflicts": conflicts,
        "overwrites": overwrites,
        "backup": backups,
        "backup_suggestion": backups,
        "requires_backup": bool(backups),
        "valid": not errors,
        "errors": errors,
    }
