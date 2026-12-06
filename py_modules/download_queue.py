"""下载队列 / 调度 / 源选择模型（下载引擎 2.0 纯后端模块）。

本模块只负责队列状态、调度顺序与源选择决策，**不直接操作 aria2、不发起任何网络请求**：

- 下载执行层（例如 ``aria2_manager``）通过 ``next_ready()`` / ``mark_running()`` /
  ``mark_complete()`` 等接口领取任务并回报状态；
- 源测速由调用方注入 ``speed_probe`` 回调（见 ``SpeedTestProbe``），测试全程离线；
- 本模块只依赖标准库，可被 ``main.py`` / ``tianyi_service.py`` 直接 import。

持久化
------
``state_path`` 指向一个 JSON 文件::

    {"version": 1, "tasks": [ ... ]}

- 目录 0700、文件 0600；
- 原子写入：同目录 mkstemp → fsync → ``os.replace`` → fsync 目录；写入失败会回滚
  内存状态，绝不留下截断的正式文件；
- 进程内 ``RLock``，避免并发读改写互相覆盖；
- 文件损坏（JSON 解析失败 / 顶层不是对象）时备份为 ``<state_path>.corrupt-<ts>``
  （0600）后回退为空队列，不阻塞插件启动；
- 从磁盘恢复时 ``running → queued``（崩溃时并没有真实下载在跑），其余状态原样保留。

任务字段
--------
::

    id, game_id, title, provider, source_url, size, priority, status,
    created_at, updated_at, attempts, max_retries, error, order,
    gid, speed_limit, next_retry_at

``status`` 取值：``queued / running / paused / complete / error``。

为尽量兼容 ``tianyi_store.TianyiTaskRecord``，以下别名在入队 / 恢复时会被归一化：
``task_id → id``、``game_title → title``、``share_url/url/down_url → source_url``、
``file_size → size``、``download_speed_limit → speed_limit``；``gid`` 原样保留为
可选字段，供 aria2 执行层关联。

调度语义
--------
- 并发上限 ``max_concurrency`` 默认 2（允许 1–3），``mark_running()`` 超限抛
  ``ConcurrencyLimitError``；
- 待执行任务数（所有非 complete 任务）上限 ``max_queue_size``，超限 ``enqueue()``
  抛 ``QueueFullError``；complete 历史最多保留 ``max_complete_history`` 条（按完成时间
  淘汰最旧）。从磁盘恢复时若旧文件本身已超过上限，会保留全部任务（避免启动丢任务），
  只是后续 ``enqueue()`` 会被拒绝；
- 去重键 ``(game_id, provider)``：已有未完成任务时 ``enqueue()`` 直接复用该任务，
  返回视图带瞬态 ``deduplicated: True``（该标记不落盘）；complete 历史不参与去重，
  允许重新下载；
- ``next_ready()`` 顺序：priority 高 → order 小 → created_at 早 → id；重试退避
  未到期的任务不会被返回；
- ``retry()`` 按指数退避 ``RETRY_BASE_DELAY * 2 ** (attempts - 1)``（封顶
  ``RETRY_MAX_DELAY``）把 error 任务重新排队；``attempts >= max_retries`` 时拒绝，
  由调用方决定是否放弃或人工重新入队。

并发说明
--------
本模块的锁只覆盖单进程；跨进程互斥由调用方保证（插件运行时只有一个 Python 进程）。
"""

from __future__ import annotations

import copy
import json
import math
import os
import re
import tempfile
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Protocol,
    Tuple,
    Union,
    runtime_checkable,
)

__all__ = [
    # 常量
    "STORE_VERSION",
    "QUEUE_FILE_NAME",
    "STATUS_QUEUED",
    "STATUS_RUNNING",
    "STATUS_PAUSED",
    "STATUS_COMPLETE",
    "STATUS_ERROR",
    "ALL_STATUSES",
    "MIN_CONCURRENCY",
    "DEFAULT_CONCURRENCY",
    "MAX_CONCURRENCY",
    "DEFAULT_MAX_QUEUE_SIZE",
    "DEFAULT_MAX_COMPLETE_HISTORY",
    "DEFAULT_MAX_RETRIES",
    "MAX_RETRIES_LIMIT",
    "RETRY_BASE_DELAY",
    "RETRY_MAX_DELAY",
    "DEFAULT_PROVIDER",
    # 异常 / 类
    "DownloadQueueError",
    "QueueFullError",
    "ConcurrencyLimitError",
    "DownloadQueue",
    "SourceCandidate",
    "SpeedTestResult",
    "SpeedTestProbe",
    "SpeedProbe",
    # 函数
    "default_state_path",
    "retry_backoff_delay",
    "select_source",
    "rank_sources",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

STORE_VERSION = 1
QUEUE_FILE_NAME = "download_queue.json"

STATUS_QUEUED = "queued"
STATUS_RUNNING = "running"
STATUS_PAUSED = "paused"
STATUS_COMPLETE = "complete"
STATUS_ERROR = "error"

ALL_STATUSES = (
    STATUS_QUEUED,
    STATUS_RUNNING,
    STATUS_PAUSED,
    STATUS_COMPLETE,
    STATUS_ERROR,
)
# 未完成（占用队列名额 / 参与去重）的状态。complete 只是历史记录。
UNFINISHED_STATUSES = frozenset({STATUS_QUEUED, STATUS_RUNNING, STATUS_PAUSED, STATUS_ERROR})
TERMINAL_STATUSES = frozenset({STATUS_COMPLETE})

MIN_CONCURRENCY = 1
DEFAULT_CONCURRENCY = 2
# 集成侧默认并发 1–3；显式配置超出范围时收敛到该区间。
MAX_CONCURRENCY = 3

DEFAULT_MAX_QUEUE_SIZE = 200
DEFAULT_MAX_COMPLETE_HISTORY = 500

DEFAULT_MAX_RETRIES = 3
MAX_RETRIES_LIMIT = 10

# 重试退避：attempts=1 → 2s，attempts=2 → 4s，……，封顶 300s。
RETRY_BASE_DELAY = 2
RETRY_MAX_DELAY = 300

DEFAULT_PROVIDER = "tianyi"

# 单个任务字段上限（防止损坏 / 恶意输入撑爆状态文件）。
MAX_TASK_ID = 64
MAX_GAME_ID = 160
MAX_TITLE = 300
MAX_PROVIDER = 40
MAX_SOURCE_URL = 8000
MAX_ERROR = 1000
MAX_GID = 128
MAX_SPEED_LIMIT = 10 * 1024 * 1024 * 1024  # 10 GiB/s，仅作字段合法范围
MAX_TASKS_ON_LOAD = 5000

_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,63}$")

# 兼容现有 tianyi_store / aria2 任务状态。
_STATUS_ALIASES = {
    "queued": STATUS_QUEUED,
    "queue": STATUS_QUEUED,
    "waiting": STATUS_QUEUED,
    "pending": STATUS_QUEUED,
    "running": STATUS_RUNNING,
    "active": STATUS_RUNNING,
    "downloading": STATUS_RUNNING,
    "download": STATUS_RUNNING,
    "paused": STATUS_PAUSED,
    "pause": STATUS_PAUSED,
    "suspended": STATUS_PAUSED,
    "complete": STATUS_COMPLETE,
    "completed": STATUS_COMPLETE,
    "done": STATUS_COMPLETE,
    "success": STATUS_COMPLETE,
    "error": STATUS_ERROR,
    "failed": STATUS_ERROR,
    "failure": STATUS_ERROR,
}
# 旧存储里可能出现、但新队列不再保留的状态：恢复时直接丢弃该任务。
_DROPPED_STATUSES = frozenset({"removed", "cancelled", "canceled", "deleted"})


# ---------------------------------------------------------------------------
# 通用小工具
# ---------------------------------------------------------------------------


def _now_ts() -> int:
    return int(time.time())


def _resolve_now(value: Optional[int]) -> int:
    """把调用方传入的时间戳归一化为非负整数；None 表示当前时间。"""
    if value is None:
        return _now_ts()
    return max(0, _safe_int(value, _now_ts()))


def _safe_int(value: Any, default: int = 0) -> int:
    """容错转 int：None/非法字符串/NaN/inf 都回退到 default。"""
    if value is None or isinstance(value, bool):
        return int(value) if isinstance(value, bool) else default
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(number):
        return default
    try:
        return int(number)
    except (OverflowError, ValueError):
        return default


def _safe_bool(value: Any, default: bool = False) -> bool:
    """容错转 bool：兼容 JSON 里可能的 "false" / 0 等表示。"""
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return bool(value)
    text = str(value).strip().lower()
    if text in {"1", "true", "yes", "on", "ok"}:
        return True
    if text in {"0", "false", "no", "off", "fail", "failed", ""}:
        return False
    return default



def _clean_text(value: Any, limit: int) -> str:
    try:
        text = str(value or "")
    except Exception:
        return ""
    return text.strip()[: max(0, int(limit))]


def _clean_task_id(value: Any) -> str:
    return _clean_text(value, MAX_TASK_ID)


def _new_task_id() -> str:
    return uuid.uuid4().hex


def _normalize_status(value: Any) -> str:
    """把状态（含旧别名）归一化为标准状态；未知状态返回空串。"""
    text = _clean_text(value, 40).lower()
    return _STATUS_ALIASES.get(text, "")


def _clamp_concurrency(value: Any) -> int:
    return max(MIN_CONCURRENCY, min(MAX_CONCURRENCY, _safe_int(value, DEFAULT_CONCURRENCY)))


def _clamp_retries(value: Any, default: int = DEFAULT_MAX_RETRIES) -> int:
    return max(0, min(MAX_RETRIES_LIMIT, _safe_int(value, default)))


def _normalize_speed_limit(value: Any) -> int:
    return max(0, min(MAX_SPEED_LIMIT, _safe_int(value, 0)))


def _task_sort_key(task: Mapping[str, Any]) -> Tuple[int, int, str]:
    return (
        _safe_int(task.get("order"), 0),
        _safe_int(task.get("created_at"), 0),
        _clean_text(task.get("id"), MAX_TASK_ID),
    )


def _task_view(task: Mapping[str, Any]) -> Dict[str, Any]:
    """返回任务的深拷贝视图：调用方修改返回值不会污染队列内部状态。"""
    return copy.deepcopy(dict(task))


def retry_backoff_delay(
    attempts: int,
    *,
    base: int = RETRY_BASE_DELAY,
    cap: int = RETRY_MAX_DELAY,
) -> int:
    """计算第 ``attempts`` 次失败后的重试等待秒数（指数退避，带封顶）。

    attempts<=0 表示还没有失败过，返回 0；attempts=1 → base，attempts=2 → 2*base，
    依此类推，最大不超过 ``cap``。
    """
    count = _safe_int(attempts, 0)
    if count <= 0:
        return 0
    base_value = max(1, _safe_int(base, RETRY_BASE_DELAY))
    cap_value = max(base_value, _safe_int(cap, RETRY_MAX_DELAY))
    # 避免 2 ** 大数导致的巨大整数运算（超过 cap 后结果必然封顶）。
    if count > 32:
        return cap_value
    return min(cap_value, base_value * (2 ** (count - 1)))


def default_state_path(base_dir: Optional[str] = None) -> str:
    """返回默认状态文件路径（``<base_dir>/download_queue.json``）。

    ``base_dir`` 为空时尝试使用 ``config.DECKY_SEND_DIR``；拿不到 config（例如纯
    单元测试）时回退到 ``~/.local/share/freedeckCY``。
    """
    if base_dir:
        directory = os.path.abspath(os.path.expanduser(str(base_dir)))
    else:
        directory = ""
        try:
            import config as _config  # 运行时插件目录里有 config.py

            directory = str(getattr(_config, "DECKY_SEND_DIR", "") or "")
        except Exception:
            directory = ""
        if not directory:
            directory = os.path.join(os.path.expanduser("~"), ".local", "share", "freedeckCY")
    return os.path.join(directory, QUEUE_FILE_NAME)


# ---------------------------------------------------------------------------
# 原子写入
# ---------------------------------------------------------------------------


def _serialize_state(payload: Mapping[str, Any]) -> str:
    """序列化状态；测试可 monkeypatch 该函数模拟磁盘写失败。"""
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _fsync_directory(directory: str) -> None:
    """尽量 fsync 目录，确保 rename 在断电后仍可见；失败不影响主流程。"""
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(directory, flags)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass


def _atomic_write_json(target: str, payload: Mapping[str, Any]) -> None:
    """原子写入 0600 JSON：先写同目录临时文件，再 ``os.replace`` 覆盖正式文件。

    序列化 / 写临时文件 / rename 任一环节失败都会删除临时文件并抛出异常，正式
    文件保持上一次的完整内容。
    """
    text = _serialize_state(payload)
    directory = os.path.dirname(target) or "."
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    fd, temp_path = tempfile.mkstemp(prefix=".download_queue_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        _fsync_directory(directory)
    except BaseException:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# 任务归一化
# ---------------------------------------------------------------------------


def _pick_value(payload: Mapping[str, Any], *keys: str, default: Any = "") -> Any:
    """按优先级取第一个非空值（用于兼容旧字段名）。"""
    for key in keys:
        value = payload.get(key)
        if value is None:
            continue
        if isinstance(value, str) and not value.strip():
            continue
        return value
    return default


def _task_from_payload(payload: Any, now: int, *, strict: bool) -> Optional[Dict[str, Any]]:
    """把入队参数 / 磁盘记录归一化为标准任务 dict。

    strict=True：入队路径，非法输入抛 ``TypeError`` / ``ValueError``；
    strict=False：恢复路径，坏记录返回 None（调用方丢弃），尽量不阻断启动。
    """
    if not isinstance(payload, Mapping):
        if strict:
            raise TypeError("任务参数必须是映射（dict）类型")
        return None

    game_id = _clean_text(payload.get("game_id"), MAX_GAME_ID)
    if not game_id:
        if strict:
            raise ValueError("game_id 不能为空")
        return None

    raw_id = _pick_value(payload, "id", "task_id")
    if raw_id:
        task_id = _clean_task_id(raw_id)
        if not _TASK_ID_RE.match(task_id):
            if strict:
                raise ValueError(f"非法的任务 id: {raw_id!r}")
            task_id = _new_task_id()
    else:
        task_id = _new_task_id()

    raw_status = _clean_text(payload.get("status", STATUS_QUEUED), 40).lower()
    if raw_status in _DROPPED_STATUSES:
        return None
    status = _normalize_status(raw_status) or STATUS_QUEUED

    title = _clean_text(
        _pick_value(payload, "title", "game_title", default=game_id), MAX_TITLE
    ) or game_id
    provider = _clean_text(
        payload.get("provider", DEFAULT_PROVIDER), MAX_PROVIDER
    ).lower() or DEFAULT_PROVIDER
    source_url = _clean_text(
        _pick_value(payload, "source_url", "url", "down_url", "direct_url", "share_url"),
        MAX_SOURCE_URL,
    )
    size = max(0, _safe_int(_pick_value(payload, "size", "file_size", default=0), 0))
    priority = _safe_int(payload.get("priority", 0), 0)
    attempts = max(0, min(999_999, _safe_int(payload.get("attempts", 0), 0)))
    max_retries = _clamp_retries(payload.get("max_retries", DEFAULT_MAX_RETRIES))
    error = _clean_text(_pick_value(payload, "error", "error_reason", default=""), MAX_ERROR)
    order = _safe_int(payload.get("order", 0), 0)
    gid = _clean_text(payload.get("gid"), MAX_GID)
    speed_limit = _normalize_speed_limit(
        _pick_value(payload, "speed_limit", "download_speed_limit", default=0)
    )

    created_at = _safe_int(payload.get("created_at", now), now)
    if created_at <= 0:
        created_at = now
    updated_at = _safe_int(payload.get("updated_at", created_at), created_at)
    updated_at = max(updated_at, created_at)

    next_retry_at = max(0, _safe_int(payload.get("next_retry_at", 0), 0))

    return {
        "id": task_id,
        "game_id": game_id,
        "title": title,
        "provider": provider,
        "source_url": source_url,
        "size": size,
        "priority": priority,
        "status": status,
        "created_at": created_at,
        "updated_at": updated_at,
        "attempts": attempts,
        "max_retries": max_retries,
        "error": error,
        "order": order,
        "gid": gid,
        "speed_limit": speed_limit,
        "next_retry_at": next_retry_at,
    }


# ---------------------------------------------------------------------------
# 队列
# ---------------------------------------------------------------------------


class DownloadQueueError(RuntimeError):
    """下载队列相关异常的基类。"""


class QueueFullError(DownloadQueueError):
    """待执行任务数量达到队列上限。"""

    def __init__(self, size: int, limit: int):
        super().__init__(f"下载队列已满（{size}/{limit}），请等待现有任务完成或调大 max_queue_size")
        self.size = int(size)
        self.limit = int(limit)


class ConcurrencyLimitError(DownloadQueueError):
    """同时 running 的任务数达到并发上限。"""

    def __init__(self, running: int, limit: int):
        super().__init__(f"并发下载数已达上限（{running}/{limit}），不能启动更多任务")
        self.running = int(running)
        self.limit = int(limit)


class DownloadQueue:
    """可持久化的下载任务队列。

    典型调度循环（执行层在 aria2 或别的下载器里）：:

        while True:
            task = queue.next_ready(claim=True)
            if task is None:
                break
            try:
                gid = await downloader.start(task)
                queue.set_gid(task["id"], gid)          # 可选，便于状态关联
                ...
                queue.mark_complete(task["id"])
            except DownloadError as exc:
                queue.mark_error(task["id"], str(exc))
                queue.retry(task["id"])                 # 退避到点后由 next_ready 重新领取

    所有公开方法都会在进程内加锁；每次状态变更都会原子落盘。
    """

    def __init__(
        self,
        state_path: str,
        *,
        max_concurrency: int = DEFAULT_CONCURRENCY,
        max_queue_size: int = DEFAULT_MAX_QUEUE_SIZE,
        max_complete_history: int = DEFAULT_MAX_COMPLETE_HISTORY,
        auto_load: bool = True,
    ):
        target = os.path.realpath(os.path.expanduser(str(state_path or "")))
        if not target:
            raise ValueError("state_path 不能为空")
        if os.path.isdir(target):
            raise ValueError(f"state_path 不能是目录: {target}")
        self._state_path = target
        self._lock = threading.RLock()
        self._max_concurrency = _clamp_concurrency(max_concurrency)
        self._max_queue_size = max(1, _safe_int(max_queue_size, DEFAULT_MAX_QUEUE_SIZE))
        self._max_complete_history = max(1, _safe_int(max_complete_history, DEFAULT_MAX_COMPLETE_HISTORY))
        self._tasks: Dict[str, Dict[str, Any]] = {}
        self._last_corrupt_backup = ""
        if auto_load:
            self._load()

    # -- 只读属性 ---------------------------------------------------------

    @property
    def state_path(self) -> str:
        return self._state_path

    @property
    def max_concurrency(self) -> int:
        return self._max_concurrency

    @property
    def max_queue_size(self) -> int:
        return self._max_queue_size

    @property
    def max_complete_history(self) -> int:
        return self._max_complete_history

    @property
    def last_corrupt_backup(self) -> str:
        """最近一次损坏回退时备份出的文件路径；没有备份过则为空串。"""
        return self._last_corrupt_backup

    def __len__(self) -> int:
        with self._lock:
            return len(self._tasks)

    # -- 加载 / 保存 ------------------------------------------------------

    def _load(self) -> None:
        with self._lock:
            self._tasks = {}
            self._cleanup_stale_temp_files()
            target = self._state_path
            if not os.path.isfile(target):
                return
            try:
                with open(target, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except Exception:
                self._backup_corrupt(target)
                return
            if not isinstance(raw, dict):
                self._backup_corrupt(target)
                return
            raw_tasks = raw.get("tasks")
            if not isinstance(raw_tasks, list):
                # 结构非法：按空队列处理，但不删除原文件（可能只是旧格式）。
                return

            now = _now_ts()
            loaded: List[Dict[str, Any]] = []
            used_ids = set()
            active_keys = set()
            for item in raw_tasks[:MAX_TASKS_ON_LOAD]:
                task = _task_from_payload(item, now, strict=False)
                if task is None:
                    continue
                # 崩溃恢复：running 任务没有真实下载在执行，重新排队。
                if task["status"] == STATUS_RUNNING:
                    task["status"] = STATUS_QUEUED
                    task["next_retry_at"] = 0
                # 重复 id 用新 id 兜底（避免 dict 覆盖丢任务）。
                if task["id"] in used_ids:
                    task["id"] = _new_task_id()
                used_ids.add(task["id"])
                key = (task["game_id"], task["provider"])
                if task["status"] in UNFINISHED_STATUSES:
                    if key in active_keys:
                        continue  # 去重：同一个 (game_id, provider) 只保留第一条未完成任务
                    active_keys.add(key)
                loaded.append(task)

            # complete 历史超限时保留最近完成的若干条。
            completed = [task for task in loaded if task["status"] == STATUS_COMPLETE]
            if len(completed) > self._max_complete_history:
                completed.sort(
                    key=lambda task: (
                        _safe_int(task.get("updated_at"), 0),
                        _safe_int(task.get("created_at"), 0),
                        task["id"],
                    )
                )
                keep = {task["id"] for task in completed[-self._max_complete_history :]}
                loaded = [
                    task
                    for task in loaded
                    if task["status"] != STATUS_COMPLETE or task["id"] in keep
                ]

            loaded.sort(key=_task_sort_key)
            for order, task in enumerate(loaded):
                task["order"] = order
            self._tasks = {task["id"]: task for task in loaded}

    def _cleanup_stale_temp_files(self) -> None:
        """清理上次崩溃遗留的 ``.download_queue_*.json`` 临时文件。

        本模块只支持单进程访问状态文件，因此这些临时文件不可能是别的进程正在写的。
        清理失败（只读目录等）不影响加载。
        """
        directory = os.path.dirname(self._state_path) or "."
        try:
            names = os.listdir(directory)
        except OSError:
            return
        for name in names:
            if not (name.startswith(".download_queue_") and name.endswith(".json")):
                continue
            try:
                os.remove(os.path.join(directory, name))
            except OSError:
                pass

    def _backup_corrupt(self, target: str) -> None:
        """把损坏的状态文件改名备份（0600），避免下次启动反复解析坏文件。"""
        stamp = _now_ts()
        backup = f"{target}.corrupt-{stamp}"
        counter = 1
        while os.path.exists(backup):
            backup = f"{target}.corrupt-{stamp}-{counter}"
            counter += 1
        try:
            os.replace(target, backup)
            try:
                os.chmod(backup, 0o600)
            except OSError:
                pass
            self._last_corrupt_backup = backup
        except OSError:
            # 备份失败（只读目录等）时至少不要让坏文件阻塞启动。
            try:
                os.remove(target)
            except OSError:
                pass

    def _save(self) -> None:
        tasks = sorted(self._tasks.values(), key=_task_sort_key)
        payload = {
            "version": STORE_VERSION,
            "tasks": [copy.deepcopy(task) for task in tasks],
        }
        _atomic_write_json(self._state_path, payload)

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        """内存变更事务：落盘失败时整体回滚，保证内存与磁盘一致。"""
        snapshot = copy.deepcopy(self._tasks)
        try:
            yield
            self._save()
        except BaseException:
            self._tasks = snapshot
            raise

    # -- 内部查询 ---------------------------------------------------------

    def _running_count(self) -> int:
        return sum(1 for task in self._tasks.values() if task["status"] == STATUS_RUNNING)

    def _unfinished_count(self) -> int:
        return sum(1 for task in self._tasks.values() if task["status"] in UNFINISHED_STATUSES)

    def _next_order(self) -> int:
        if not self._tasks:
            return 0
        return max(int(task.get("order", 0)) for task in self._tasks.values()) + 1

    def _find_duplicate(self, game_id: str, provider: str) -> Optional[Dict[str, Any]]:
        matches = [
            task
            for task in self._tasks.values()
            if task["status"] in UNFINISHED_STATUSES
            and task["game_id"] == game_id
            and task["provider"] == provider
        ]
        if not matches:
            return None
        matches.sort(key=_task_sort_key)
        return matches[0]

    def _ready_tasks(self, now: int) -> List[Dict[str, Any]]:
        ready = [
            task
            for task in self._tasks.values()
            if task["status"] == STATUS_QUEUED
            and _safe_int(task.get("next_retry_at"), 0) <= now
        ]
        ready.sort(
            key=lambda task: (
                -_safe_int(task.get("priority"), 0),
                _task_sort_key(task),
            )
        )
        return ready

    def _prune_complete_history(self) -> None:
        completed = [task for task in self._tasks.values() if task["status"] == STATUS_COMPLETE]
        if len(completed) <= self._max_complete_history:
            return
        # 按完成时间（updated_at）保留最新的若干条，而不是按入队 order。
        completed.sort(
            key=lambda task: (
                _safe_int(task.get("updated_at"), 0),
                _safe_int(task.get("created_at"), 0),
                task["id"],
            )
        )
        for task in completed[: len(completed) - self._max_complete_history]:
            self._tasks.pop(task["id"], None)

    # -- 入队 / 删除 / 查询 ------------------------------------------------

    def enqueue(
        self,
        task: Optional[Mapping[str, Any]] = None,
        /,
        *,
        now: Optional[int] = None,
        **fields: Any,
    ) -> Dict[str, Any]:
        """新增下载任务并返回任务视图。

        参数可以二选一（也可组合，``fields`` 覆盖 ``task``）：

        - ``queue.enqueue({"game_id": ..., "title": ...})`` —— 适合直接传旧任务 dict；
        - ``queue.enqueue(game_id=..., title=..., provider=..., source_url=...)``。

        去重：若已有相同 ``(game_id, provider)`` 的未完成任务，直接返回已有任务，
        返回视图额外带 ``deduplicated: True``（不落盘）。
        """
        payload: Dict[str, Any] = {}
        if task is not None:
            if not isinstance(task, Mapping):
                raise TypeError("任务参数必须是映射（dict）类型")
            payload.update(task)
        payload.update(fields)
        payload_now = payload.pop("now", None)
        timestamp = _resolve_now(now if now is not None else payload_now)

        candidate = _task_from_payload(payload, timestamp, strict=True)
        if candidate is None:  # pragma: no cover - strict=True 时不会返回 None
            raise ValueError("非法任务参数")

        with self._lock:
            duplicate = self._find_duplicate(candidate["game_id"], candidate["provider"])
            if duplicate is not None:
                view = _task_view(duplicate)
                view["deduplicated"] = True
                return view
            if candidate["id"] in self._tasks:
                raise ValueError(f"任务 id 已存在: {candidate['id']}")
            if self._unfinished_count() >= self._max_queue_size:
                raise QueueFullError(self._unfinished_count(), self._max_queue_size)

            candidate.update(
                {
                    "status": STATUS_QUEUED,
                    "attempts": 0,
                    "error": "",
                    "order": self._next_order(),
                    "created_at": timestamp,
                    "updated_at": timestamp,
                    "next_retry_at": 0,
                }
            )
            with self._transaction():
                self._tasks[candidate["id"]] = candidate
            return _task_view(self._tasks[candidate["id"]])

    def remove(self, task_id: str) -> bool:
        """删除任务（含 running，调用方需自行取消真实下载）；成功返回 True。"""
        target_id = _clean_task_id(task_id)
        if not target_id:
            return False
        with self._lock:
            if target_id not in self._tasks:
                return False
            with self._transaction():
                del self._tasks[target_id]
            return True

    def get(self, task_id: str) -> Optional[Dict[str, Any]]:
        target_id = _clean_task_id(task_id)
        if not target_id:
            return None
        with self._lock:
            task = self._tasks.get(target_id)
            return _task_view(task) if task is not None else None

    def list(
        self,
        *,
        status: Optional[Union[str, Sequence[str]]] = None,
        provider: Optional[str] = None,
        include_complete: bool = True,
    ) -> List[Dict[str, Any]]:
        """按调度顺序返回任务视图列表（可按状态 / 来源过滤）。"""
        statuses: Optional[set] = None
        if status is not None:
            raw_values = [status] if isinstance(status, str) else list(status)
            statuses = set()
            for value in raw_values:
                normalized = _normalize_status(value)
                if not normalized:
                    raise ValueError(f"未知任务状态: {value!r}")
                statuses.add(normalized)
        provider_filter = _clean_text(provider, MAX_PROVIDER).lower() if provider is not None else ""
        with self._lock:
            tasks = [
                task
                for task in self._tasks.values()
                if (statuses is None or task["status"] in statuses)
                and (not provider_filter or task["provider"] == provider_filter)
                and (include_complete or task["status"] != STATUS_COMPLETE)
            ]
            tasks.sort(key=_task_sort_key)
            return [_task_view(task) for task in tasks]

    def stats(self, *, now: Optional[int] = None) -> Dict[str, Any]:
        """返回队列统计摘要（供 UI / 诊断使用）。"""
        timestamp = _resolve_now(now)
        with self._lock:
            by_status = {status: 0 for status in ALL_STATUSES}
            for task in self._tasks.values():
                by_status[task["status"]] = by_status.get(task["status"], 0) + 1
            running = by_status[STATUS_RUNNING]
            ready_count = len(self._ready_tasks(timestamp))
            return {
                "total": len(self._tasks),
                "unfinished": self._unfinished_count(),
                "running": running,
                "ready": ready_count,
                "available_slots": max(0, self._max_concurrency - running),
                "by_status": by_status,
                "max_concurrency": self._max_concurrency,
                "max_queue_size": self._max_queue_size,
                "max_complete_history": self._max_complete_history,
                "state_path": self._state_path,
            }

    # -- 调度 -------------------------------------------------------------

    def next_ready(
        self,
        *,
        now: Optional[int] = None,
        claim: bool = False,
    ) -> Optional[Dict[str, Any]]:
        """返回下一个可执行任务；没有可用名额 / 没有就绪任务时返回 None。

        - 并发已满（running >= max_concurrency）时返回 None；
        - 重试退避未到期的任务不会被返回；
        - ``claim=True`` 时在同一次加锁内把任务置为 running（等价于随后调用
          ``mark_running``，但不会出现先查后改的并发窗口）。
        """
        timestamp = _resolve_now(now)
        with self._lock:
            if self._running_count() >= self._max_concurrency:
                return None
            ready = self._ready_tasks(timestamp)
            if not ready:
                return None
            chosen = ready[0]
            if not claim:
                return _task_view(chosen)
            with self._transaction():
                chosen["status"] = STATUS_RUNNING
                chosen["updated_at"] = timestamp
                chosen["next_retry_at"] = 0
            return _task_view(self._tasks[chosen["id"]])

    def next_ready_batch(
        self,
        limit: Optional[int] = None,
        *,
        now: Optional[int] = None,
        claim: bool = False,
    ) -> List[Dict[str, Any]]:
        """一次领取最多 ``limit`` 个就绪任务（默认填满可用并发名额）。"""
        timestamp = _resolve_now(now)
        with self._lock:
            slots = max(0, self._max_concurrency - self._running_count())
            if slots <= 0:
                return []
            count = slots if limit is None else max(0, min(slots, _safe_int(limit, 0)))
            if count <= 0:
                return []
            chosen = self._ready_tasks(timestamp)[:count]
            if not chosen:
                return []
            if claim:
                with self._transaction():
                    for task in chosen:
                        task["status"] = STATUS_RUNNING
                        task["updated_at"] = timestamp
                        task["next_retry_at"] = 0
            return [_task_view(task) for task in chosen]

    def mark_running(self, task_id: str, *, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """把 queued 任务置为 running；并发超限抛 ``ConcurrencyLimitError``。

        正常调度链路应先用 ``next_ready(claim=True)``；直接调用本方法会忽略
        ``next_retry_at`` 退避时间（视为调用方显式要求立刻启动）。
        """
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            if task["status"] == STATUS_RUNNING:
                return _task_view(task)
            if task["status"] != STATUS_QUEUED:
                return None
            running = self._running_count()
            if running >= self._max_concurrency:
                raise ConcurrencyLimitError(running, self._max_concurrency)
            with self._transaction():
                task["status"] = STATUS_RUNNING
                task["updated_at"] = timestamp
                task["next_retry_at"] = 0
            return _task_view(task)

    def mark_complete(self, task_id: str, *, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """把任务置为 complete（幂等），并清理错误 / 退避信息、裁剪历史。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            if task["status"] == STATUS_COMPLETE:
                return _task_view(task)
            with self._transaction():
                task["status"] = STATUS_COMPLETE
                task["updated_at"] = timestamp
                task["error"] = ""
                task["next_retry_at"] = 0
                self._prune_complete_history()
            return _task_view(task)

    def mark_error(
        self,
        task_id: str,
        error: str = "",
        *,
        now: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """记录一次失败：attempts+1、status=error；complete 任务不会被改回 error。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None or task["status"] == STATUS_COMPLETE:
                return None
            with self._transaction():
                task["attempts"] = min(999_999, int(task.get("attempts", 0)) + 1)
                task["status"] = STATUS_ERROR
                task["error"] = _clean_text(error, MAX_ERROR)
                task["updated_at"] = timestamp
                task["next_retry_at"] = 0
            return _task_view(task)

    def retry(self, task_id: str, *, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """把 error 任务按指数退避重新排队；超过最大重试次数时拒绝并返回 None。

        成功后任务变为 queued 且 ``next_retry_at = now + 退避秒数``，到点前
        ``next_ready()`` 不会返回它；``attempts`` 不变（下一次 ``mark_error`` 再 +1）。
        """
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None or task["status"] != STATUS_ERROR:
                return None
            attempts = max(0, _safe_int(task.get("attempts"), 0))
            max_retries = _clamp_retries(task.get("max_retries", DEFAULT_MAX_RETRIES))
            if attempts >= max_retries:
                return None
            delay = retry_backoff_delay(attempts)
            with self._transaction():
                task["status"] = STATUS_QUEUED
                task["updated_at"] = timestamp
                task["next_retry_at"] = timestamp + delay if delay > 0 else 0
            return _task_view(task)

    def can_retry(self, task_id: str) -> bool:
        """判断 error 任务是否还在重试额度内。"""
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None or task["status"] != STATUS_ERROR:
                return False
            attempts = max(0, _safe_int(task.get("attempts"), 0))
            return attempts < _clamp_retries(task.get("max_retries", DEFAULT_MAX_RETRIES))

    # -- 暂停 / 继续 / 重排 ------------------------------------------------

    def pause(self, task_id: str, *, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """暂停 queued / running 任务（running 暂停后释放并发名额）。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            if task["status"] == STATUS_PAUSED:
                return _task_view(task)
            if task["status"] not in (STATUS_QUEUED, STATUS_RUNNING):
                return None
            with self._transaction():
                task["status"] = STATUS_PAUSED
                task["updated_at"] = timestamp
            return _task_view(task)

    def resume(self, task_id: str, *, now: Optional[int] = None) -> Optional[Dict[str, Any]]:
        """继续 paused 任务（保持原 order 重新参与调度）；queued / running 幂等返回。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            if task["status"] in (STATUS_QUEUED, STATUS_RUNNING):
                return _task_view(task)
            if task["status"] != STATUS_PAUSED:
                return None
            with self._transaction():
                task["status"] = STATUS_QUEUED
                task["updated_at"] = timestamp
                task["next_retry_at"] = 0
            return _task_view(task)

    def reorder(self, task_ids: Sequence[str]) -> List[Dict[str, Any]]:
        """按给定的 id 顺序重排；未列出的任务保持原相对顺序排在后面。

        传入完整 id 列表即整体重排；仅传部分 id 时这些任务会被提到最前面。
        返回重排后的完整任务列表。
        """
        if isinstance(task_ids, (str, bytes)):
            raise TypeError("task_ids 必须是 id 序列，而不是单个字符串")
        try:
            raw_ids = list(task_ids)
        except TypeError as exc:
            raise TypeError("task_ids 必须是 id 序列") from exc
        ordered_ids = [_clean_task_id(value) for value in raw_ids]
        if any(not value for value in ordered_ids):
            raise ValueError("task_ids 中存在空 id")
        if len(set(ordered_ids)) != len(ordered_ids):
            raise ValueError("task_ids 中存在重复 id")
        with self._lock:
            missing = [value for value in ordered_ids if value not in self._tasks]
            if missing:
                raise ValueError(f"任务不存在: {', '.join(missing)}")
            given = set(ordered_ids)
            remaining = sorted(
                (task for task in self._tasks.values() if task["id"] not in given),
                key=_task_sort_key,
            )
            final_ids = ordered_ids + [task["id"] for task in remaining]
            with self._transaction():
                for order, target_id in enumerate(final_ids):
                    self._tasks[target_id]["order"] = order
            return self.list()

    # -- 运行参数 / 字段更新 ------------------------------------------------

    def set_max_concurrency(self, limit: int) -> int:
        """调整并发上限（收敛到 1–3），返回实际生效值。"""
        with self._lock:
            self._max_concurrency = _clamp_concurrency(limit)
            return self._max_concurrency

    def set_speed_limit(
        self,
        task_id: str,
        limit: int,
        *,
        now: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """设置单任务速度上限（字节/秒，0 表示不限速）。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            value = _normalize_speed_limit(limit)
            if int(task.get("speed_limit", 0)) == value:
                return _task_view(task)
            with self._transaction():
                task["speed_limit"] = value
                task["updated_at"] = timestamp
            return _task_view(task)

    def set_gid(
        self,
        task_id: str,
        gid: str,
        *,
        now: Optional[int] = None,
    ) -> Optional[Dict[str, Any]]:
        """记录执行层（aria2）返回的 gid，用于状态关联 / 崩溃后恢复下载。"""
        timestamp = _resolve_now(now)
        target_id = _clean_task_id(task_id)
        with self._lock:
            task = self._tasks.get(target_id)
            if task is None:
                return None
            value = _clean_text(gid, MAX_GID)
            if task.get("gid", "") == value:
                return _task_view(task)
            with self._transaction():
                task["gid"] = value
                task["updated_at"] = timestamp
            return _task_view(task)


# ---------------------------------------------------------------------------
# 源选择 / 测速结果模型（仅数据结构与选择策略，不发起网络请求）
# ---------------------------------------------------------------------------


@dataclass
class SpeedTestResult:
    """一次源测速的结果（只做数据模型，网络测速由调用方实现）。

    ``speed`` 单位为字节/秒；``ok=False`` 表示测速失败。调用方实现的测速函数可以
    直接返回本对象，也可以返回 int（字节/秒）或 ``{"speed": int, "ok": bool}``。
    """

    provider: str = ""
    url: str = ""
    speed: int = 0
    ok: bool = False
    latency_ms: int = 0
    sample_bytes: int = 0
    duration_ms: int = 0
    error: str = ""
    tested_at: int = 0

    def __post_init__(self) -> None:
        self.provider = _clean_text(self.provider, MAX_PROVIDER).lower()
        self.url = _clean_text(self.url, MAX_SOURCE_URL)
        self.speed = max(0, _safe_int(self.speed, 0))
        self.ok = _safe_bool(self.ok, False)
        self.latency_ms = max(0, _safe_int(self.latency_ms, 0))
        self.sample_bytes = max(0, _safe_int(self.sample_bytes, 0))
        self.duration_ms = max(0, _safe_int(self.duration_ms, 0))
        self.error = _clean_text(self.error, MAX_ERROR)
        self.tested_at = max(0, _safe_int(self.tested_at, 0))

    @property
    def speed_mbps(self) -> float:
        """测速结果换算成 MiB/s，便于展示。"""
        return round(self.speed / (1024.0 * 1024.0), 2)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "url": self.url,
            "speed": self.speed,
            "ok": self.ok,
            "latency_ms": self.latency_ms,
            "sample_bytes": self.sample_bytes,
            "duration_ms": self.duration_ms,
            "error": self.error,
            "tested_at": self.tested_at,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SpeedTestResult":
        if not isinstance(data, Mapping):
            raise TypeError("SpeedTestResult 需要映射类型")
        return cls(
            provider=data.get("provider", ""),
            url=data.get("url", data.get("source_url", "")),
            speed=data.get("speed", 0),
            ok=data.get("ok", False),
            latency_ms=data.get("latency_ms", 0),
            sample_bytes=data.get("sample_bytes", 0),
            duration_ms=data.get("duration_ms", 0),
            error=data.get("error", ""),
            tested_at=data.get("tested_at", 0),
        )


@runtime_checkable
class SpeedTestProbe(Protocol):
    """测速回调协议（接口定义，本模块不提供联网实现）。

    调用方注入形如 ``probe(candidate) -> SpeedTestResult | int | dict | None`` 的
    可调用对象即可；返回值含义：

    - ``SpeedTestResult``：``ok=True`` 时取其 ``speed``；
    - ``int`` / ``float``：直接视为字节/秒；
    - ``Mapping``：读取 ``speed``（可选 ``ok``，显式 ``ok=False`` 视为失败）；
    - ``None`` / 抛异常：视为探测失败（速度按 0 计，不中断选择）。
    """

    def __call__(
        self, candidate: "SourceCandidate"
    ) -> Optional[Union["SpeedTestResult", int, float, Mapping[str, Any]]]:
        ...


# ``SpeedProbe`` 作为更短的名字暴露，便于集成代码使用。
SpeedProbe = SpeedTestProbe

ProbeResult = Union[SpeedTestResult, int, float, Mapping[str, Any], None]


@dataclass
class SourceCandidate:
    """一个可下载源（不包含网络逻辑）。

    ``priority`` 越大越优先；``failed_attempts`` 是该源历史失败次数；``speed``
    可在构造时填入已知测速值，``select_source`` 注入 probe 时会覆盖为探测值。
    """

    provider: str = ""
    url: str = ""
    priority: int = 0
    size: int = 0
    failed_attempts: int = 0
    speed: int = 0

    def __post_init__(self) -> None:
        self.provider = _clean_text(self.provider, MAX_PROVIDER).lower()
        self.url = _clean_text(self.url, MAX_SOURCE_URL)
        self.priority = _safe_int(self.priority, 0)
        self.size = max(0, _safe_int(self.size, 0))
        self.failed_attempts = max(0, _safe_int(self.failed_attempts, 0))
        self.speed = max(0, _safe_int(self.speed, 0))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "provider": self.provider,
            "url": self.url,
            "priority": self.priority,
            "size": self.size,
            "failed_attempts": self.failed_attempts,
            "speed": self.speed,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "SourceCandidate":
        """从 dict 构造，兼容 catalog / 旧任务的字段别名。"""
        if not isinstance(data, Mapping):
            raise TypeError("SourceCandidate 需要映射类型")
        provider = _pick_value(data, "provider", "source", "service", default="")
        url = _pick_value(
            data, "url", "source_url", "down_url", "direct_url", "share_url", default=""
        )
        size = _pick_value(data, "size", "file_size", "filesize", default=0)
        failed = _pick_value(
            data, "failed_attempts", "failures", "fail_count", "failure_count", default=0
        )
        speed = _pick_value(data, "speed", "measured_speed", "probe_speed", default=0)
        return cls(
            provider=_clean_text(provider, MAX_PROVIDER),
            url=_clean_text(url, MAX_SOURCE_URL),
            priority=_safe_int(data.get("priority", 0), 0),
            size=max(0, _safe_int(size, 0)),
            failed_attempts=max(0, _safe_int(failed, 0)),
            speed=max(0, _safe_int(speed, 0)),
        )


def _coerce_candidate(value: Any) -> Optional[SourceCandidate]:
    """把候选（对象 / dict）归一化为 SourceCandidate；无法识别时返回 None。"""
    if isinstance(value, SourceCandidate):
        return value
    if isinstance(value, Mapping):
        try:
            return SourceCandidate.from_dict(value)
        except Exception:
            return None
    return None


def _coerce_probe_speed(result: ProbeResult) -> int:
    """把测速回调的返回值归一化为非负字节/秒。"""
    if result is None:
        return 0
    if isinstance(result, SpeedTestResult):
        return max(0, result.speed) if result.ok else 0
    if isinstance(result, Mapping):
        if "ok" in result and not _safe_bool(result.get("ok"), True):
            return 0
        return max(0, _safe_int(result.get("speed", 0), 0))
    if isinstance(result, bool):
        return int(result)
    if isinstance(result, (int, float)):
        return max(0, _safe_int(result, 0))
    # 其他模型（例如调用方自定义结果）尝试读取 speed 属性。
    return max(0, _safe_int(getattr(result, "speed", 0), 0))


def _measure_speed(candidate: SourceCandidate, speed_probe: Optional[Callable[..., Any]]) -> int:
    """调用注入的测速函数；异常一律视为 0，测速失败不能打断源选择。"""
    if speed_probe is None:
        return max(0, _safe_int(candidate.speed, 0))
    try:
        result = speed_probe(candidate)
    except Exception:
        return 0
    return _coerce_probe_speed(result)


def rank_sources(
    candidates: Iterable[Any],
    speed_probe: Optional[Callable[[SourceCandidate], Any]] = None,
    *,
    provider: Optional[str] = None,
) -> List[SourceCandidate]:
    """按优先级 / 探测速度 / 失败次数排序候选源，返回排好序的副本。

    排序键：priority 降序 → 探测速度降序 → failed_attempts 升序 → 输入顺序。
    空 url 或无法识别的候选会被忽略；探测函数抛异常按速度 0 处理。
    ``provider`` 不为空时只保留该来源。
    返回对象里的 ``speed`` 已替换为本次探测到的速度。
    """
    provider_filter = _clean_text(provider, MAX_PROVIDER).lower() if provider is not None else ""
    items: List[Tuple[SourceCandidate, int]] = []
    for index, raw in enumerate(candidates or ()):
        candidate = _coerce_candidate(raw)
        if candidate is None or not candidate.url:
            continue
        if provider_filter and candidate.provider != provider_filter:
            continue
        measured = _measure_speed(candidate, speed_probe)
        try:
            ranked = replace(candidate, speed=measured)
        except Exception:  # pragma: no cover - dataclass replace 理论上不会失败
            ranked = SourceCandidate.from_dict(candidate.to_dict())
            ranked.speed = measured
        items.append((ranked, index))
    items.sort(
        key=lambda pair: (
            -pair[0].priority,
            -pair[0].speed,
            pair[0].failed_attempts,
            pair[1],
        )
    )
    return [candidate for candidate, _ in items]


def select_source(
    candidates: Iterable[Any],
    speed_probe: Optional[Callable[[SourceCandidate], Any]] = None,
    *,
    provider: Optional[str] = None,
) -> Optional[SourceCandidate]:
    """从候选源中选择最佳源；没有可用候选时返回 None。

    选择顺序：priority 高 → 探测速度高 → failed_attempts 少 → 输入顺序靠前。
    ``speed_probe`` 可注入，测试无需联网；不传时使用候选自带 ``speed`` 字段。
    """
    ranked = rank_sources(candidates, speed_probe, provider=provider)
    return ranked[0] if ranked else None
