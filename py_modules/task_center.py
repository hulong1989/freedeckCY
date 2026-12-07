"""原生任务中心聚合（纯函数模块）。

设计目标
========
供 ``tianyi_service`` 的原生任务中心接口与 QAM 面板复用，只做内存里的视图/聚合：

- **只依赖标准库**：不 import decky、不 import 插件内其它模块；
- **无副作用**：导入时不读写文件、不访问网络、不修改入参，可被任意进程安全 import；
- **JSON-safe**：返回值只含 str / int / float / bool / list / dict，可直接 ``json.dumps``；
- **不含中文 UI 文案**：输出只使用英文阶段常量与字段名，标题等原始字段按原样透传。

输入
====
任务字典（``dict`` / 任意 ``Mapping``），字段取自 ``tianyi_service._task_to_view``::

    task_id, game_id, game_title, file_name, status, progress, speed,
    error_reason, install_status, install_message, installed_path,
    post_processed, platform, updated_at

``status`` / ``install_status`` 取值以 ``tianyi_service.py`` 为准（勿臆造）：

- ``status``：``waiting`` / ``active`` / ``paused`` / ``error`` / ``complete`` /
  ``removed``。其中 ``active`` 等来自 aria2 状态回写（``_refresh_tasks_locked``：
  ``task.status = status``）；``waiting`` 用于新建任务与换链重下（``start_install`` /
  ``_readd_task_download``）；``paused`` / ``active`` 由暂停/恢复接口写入；
  ``removed`` 由移除接口写入；``error`` 用于下载校验失败或连续同步失败。
  另兼容历史别名 ``downloading`` / ``queued`` / ``pending``（见 ``pause_all_tasks``
  的状态归一判断）。
- ``install_status``：``pending``（初始）/ ``waiting``（下载完成待安装）/
  ``installing``（安装中）/ ``installed``（已安装）/ ``failed``（可自动重试的安装失败）/
  ``gave_up``（重试用尽，需用户重试）/ ``bundled``（分卷包的非安装主文件）。

阶段映射（:func:`normalize_phase`）
==================================
=================================  ==========================================
status / install_status              phase
=================================  ==========================================
``removed``                          ``removed``
``error``                            ``error``
``paused``                           ``paused``
``active`` / ``downloading``         ``downloading``
``waiting`` / ``queued`` /          ``queued``
``pending``
``complete`` + ``failed`` /         ``install_failed``
``gave_up`` / ``error``
``complete`` + ``installing`` /     ``installing``
``waiting`` / ``pending``
``complete`` + 其它                  ``complete``
其它 / 缺失                           ``unknown``
=================================  ==========================================

注意：``status`` 优先于 ``install_status``（例如下载中又残留上一次安装失败时，
仍然显示 ``downloading``）；``removed`` / ``error`` 恒为终态失败/结束语义。

视图与聚合
==========
- :func:`build_task_view`：在任务原始字段之上追加 ``phase`` / ``title`` / ``percent`` /
  ``is_active`` / ``is_failed`` / ``is_finished`` / ``size_bytes`` /
  ``downloaded_bytes`` / ``eta_seconds`` / ``group_total`` / ``actions``；
- :func:`build_task_center`：按阶段把任务分成 active / failed / recent 三组并统计。

三组互不重叠且覆盖全部任务（``unknown`` 归入 active，因为状态未知时不应当作
已完成或已失败；这与 ``tianyi_service._count_active_tasks`` 把非终态任务都算作
活跃任务的语义一致）：

- ``active``：非终态任务（downloading / queued / paused / installing / unknown），
  按 ``updated_at`` 降序、再按 ``task_id`` 升序；
- ``failed``：``error`` / ``install_failed``，按 ``updated_at`` 降序（稳定排序，
  时间相同保持输入顺序）；
- ``recent``：终态 ``complete`` / ``removed``，按 ``updated_at`` 降序，截断到
  ``recent_limit``（1..100，默认 20）。

``is_active`` / ``is_failed`` / ``is_finished`` 与上述三组一一对应，即每个任务恰好
有一个标志为真。

动作按钮
========
::

    {"pause": bool, "resume": bool, "retry": bool,
     "fallback_retry": bool, "diagnose": bool, "remove": bool}

- ``pause``：仅 downloading / queued（安装中、暂停中不可再暂停）；
- ``resume``：仅 paused；
- ``retry``：error / install_failed（含下载完成后安装失败的 complete）；
- ``fallback_retry`` / ``diagnose``：仅失败任务（error / install_failed）；
- ``remove``：只要不是 removed 都可移除。

进度估算
========
``build_task_view`` 在原始 ``file_size`` / ``progress`` / ``speed`` 上追加：

- ``size_bytes``：文件总大小（非负整数，缺失/非法按 0）；
- ``downloaded_bytes``：按 percent 估算的已下载量，complete 时等于总大小；
- ``eta_seconds``：仅 downloading/queued 且 speed>0 时按剩余量/速度向上取整，否则 None；
- ``group_total`` / ``group_id``：分卷组信息（缺失按 0/空串）。

容错约定
========
任务字段缺失、类型异常、``progress`` 为负/超界/NaN、``updated_at`` 缺失或为负数、
``task_id`` 重复、迭代里混入非 Mapping 元素时都不会抛异常：跳过非法元素、按 0 处理
非法数值、按输入顺序稳定排序。
"""

from __future__ import annotations

import math
import time
from collections.abc import Iterable, Mapping
from typing import Any, Dict, List

__all__ = [
    # 阶段常量
    "PHASE_DOWNLOADING",
    "PHASE_QUEUED",
    "PHASE_PAUSED",
    "PHASE_INSTALLING",
    "PHASE_COMPLETE",
    "PHASE_INSTALL_FAILED",
    "PHASE_ERROR",
    "PHASE_REMOVED",
    "PHASE_UNKNOWN",
    # 函数
    "normalize_phase",
    "build_task_view",
    "build_task_center",
]

# ---------------------------------------------------------------------------
# 阶段常量（供前端/RPC 直接比较，禁止改字面量）
# ---------------------------------------------------------------------------

PHASE_DOWNLOADING = "downloading"
PHASE_QUEUED = "queued"
PHASE_PAUSED = "paused"
PHASE_INSTALLING = "installing"
PHASE_COMPLETE = "complete"
PHASE_INSTALL_FAILED = "install_failed"
PHASE_ERROR = "error"
PHASE_REMOVED = "removed"
PHASE_UNKNOWN = "unknown"

#: 非终态阶段：仍会流转，归入 active 组。
_ACTIVE_PHASES = frozenset({
    PHASE_DOWNLOADING,
    PHASE_QUEUED,
    PHASE_PAUSED,
    PHASE_INSTALLING,
    PHASE_UNKNOWN,
})
#: 失败阶段：归入 failed 组。
_FAILED_PHASES = frozenset({PHASE_ERROR, PHASE_INSTALL_FAILED})
#: 终态结束阶段：归入 recent 组。
_FINISHED_PHASES = frozenset({PHASE_COMPLETE, PHASE_REMOVED})

#: 可直接用阶段名做 counts 键的阶段。
_DIRECT_COUNT_PHASES = frozenset({
    PHASE_DOWNLOADING,
    PHASE_QUEUED,
    PHASE_PAUSED,
    PHASE_INSTALLING,
    PHASE_ERROR,
    PHASE_COMPLETE,
})

#: 任务标题都缺失时的兜底标题（英文，避免污染中文 UI 文案）。
_FALLBACK_TITLE = "task"

#: ``progress`` 合法区间与保留小数位。
_PERCENT_MIN = 0.0
_PERCENT_MAX = 100.0
_PERCENT_DIGITS = 1

#: ``recent_limit`` 默认值与收敛区间。
_DEFAULT_RECENT_LIMIT = 20
_MIN_RECENT_LIMIT = 1
_MAX_RECENT_LIMIT = 100


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _clean_text(value: Any) -> str:
    """转成去首尾空白的字符串（None -> ""），任何类型都不抛异常。"""
    if value is None:
        return ""
    if isinstance(value, str):
        return value.strip()
    try:
        return str(value).strip()
    except Exception:  # pragma: no cover - 极端的自定义对象，仅防御
        return ""


def _safe_float(value: Any, default: float = 0.0) -> float:
    """宽松转 float；失败回退默认值。"""
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _safe_int_value(value: Any, default: int = 0) -> int:
    """宽松转非负 int；失败/负数回退默认值。"""
    number = _safe_float(value, float(default))
    if not math.isfinite(number):
        return default
    try:
        return max(0, int(number))
    except (OverflowError, ValueError):  # pragma: no cover - isfinite 后不会触发
        return default


def _safe_timestamp(value: Any) -> int:
    """宽松转时间戳（UTC epoch 秒）；NaN/inf/非法值按 0，负数原样保留。"""
    number = _safe_float(value, 0.0)
    if not math.isfinite(number):
        return 0
    try:
        return int(number)
    except (OverflowError, ValueError):  # pragma: no cover - isfinite 后不会触发
        return 0


def _percent_value(progress: Any) -> float:
    """把下载进度换算成 0..100、保留 1 位小数的百分比。"""
    number = _safe_float(progress, _PERCENT_MIN)
    if math.isnan(number):
        return _PERCENT_MIN
    clamped = min(_PERCENT_MAX, max(_PERCENT_MIN, number))
    return round(clamped, _PERCENT_DIGITS)


def _pick_title(task: Mapping[str, Any]) -> str:
    """按 game_title -> file_name -> game_id -> 'task' 的顺序取展示标题。"""
    for key in ("game_title", "file_name", "game_id"):
        text = _clean_text(task.get(key))
        if text:
            return text
    return _FALLBACK_TITLE


def _build_actions(phase: str) -> Dict[str, bool]:
    """按阶段给出操作按钮是否可用。"""
    failed = phase in _FAILED_PHASES
    return {
        "pause": phase in (PHASE_DOWNLOADING, PHASE_QUEUED),
        "resume": phase == PHASE_PAUSED,
        "retry": failed,
        "fallback_retry": failed,
        "diagnose": failed,
        "remove": phase != PHASE_REMOVED,
    }


def _build_view(task: Mapping[str, Any], now: int | None = None) -> Dict[str, Any]:
    """内部版本：构造任务展示结构（``now`` 预留，当前不影响输出）。"""
    view: Dict[str, Any] = dict(task)
    phase = normalize_phase(task)
    percent = _percent_value(task.get("progress"))
    size_bytes = _safe_int_value(task.get("file_size"))
    speed = _safe_int_value(task.get("speed"))
    if phase == PHASE_COMPLETE:
        downloaded_bytes = size_bytes
    elif size_bytes > 0:
        downloaded_bytes = min(size_bytes, int(round(size_bytes * percent / 100.0)))
    else:
        downloaded_bytes = 0
    eta_seconds: int | None = None
    if speed > 0 and size_bytes > downloaded_bytes and phase in (PHASE_DOWNLOADING, PHASE_QUEUED):
        eta_seconds = int(math.ceil((size_bytes - downloaded_bytes) / speed))
    view["phase"] = phase
    view["title"] = _pick_title(task)
    view["percent"] = percent
    view["size_bytes"] = size_bytes
    view["downloaded_bytes"] = downloaded_bytes
    view["eta_seconds"] = eta_seconds
    view["group_total"] = _safe_int_value(task.get("group_total"))
    view["group_id"] = _clean_text(task.get("group_id"))
    view["is_active"] = phase in _ACTIVE_PHASES
    view["is_failed"] = phase in _FAILED_PHASES
    view["is_finished"] = phase in _FINISHED_PHASES
    view["actions"] = _build_actions(phase)
    return view


def _now_value(now: int | None) -> int:
    """解析 ``now``；None/非法值回退到当前 wall-clock 秒级时间戳。"""
    if now is not None:
        try:
            return int(now)
        except (TypeError, ValueError, OverflowError):
            pass
    return int(time.time())


def _recent_limit_value(recent_limit: Any) -> int:
    """把 ``recent_limit`` 收敛到 1..100；非法值回退默认 20。"""
    try:
        number = int(recent_limit)
    except (TypeError, ValueError, OverflowError):
        return _DEFAULT_RECENT_LIMIT
    return max(_MIN_RECENT_LIMIT, min(_MAX_RECENT_LIMIT, number))


def _active_sort_key(view: Mapping[str, Any]) -> tuple:
    """active 组排序键：updated_at 降序，再按 task_id 升序。"""
    return (
        -_safe_timestamp(view.get("updated_at")),
        _clean_text(view.get("task_id")),
    )


def _updated_sort_key(view: Mapping[str, Any]) -> int:
    """failed / recent 组排序键：updated_at 降序（稳定排序保留输入顺序）。"""
    return -_safe_timestamp(view.get("updated_at"))


# ---------------------------------------------------------------------------
# 对外接口
# ---------------------------------------------------------------------------


def normalize_phase(task: Mapping[str, Any]) -> str:
    """把任务 ``status`` + ``install_status`` 归一成任务中心阶段常量。

    参数
    ----
    task
        任务字典（``tianyi_service._task_to_view`` 结构）。非 ``Mapping`` 或字段
        缺失/类型异常时一律返回 ``PHASE_UNKNOWN``，不会抛异常。

    返回
    ----
    九个 ``PHASE_*`` 常量之一；映射规则见模块文档。
    """
    if not isinstance(task, Mapping):
        return PHASE_UNKNOWN
    status = _clean_text(task.get("status")).lower()
    install_status = _clean_text(task.get("install_status")).lower()

    # 1) 下载终态/暂停：直接由 status 决定。
    if status == "removed":
        return PHASE_REMOVED
    if status == "error":
        return PHASE_ERROR
    if status == "paused":
        return PHASE_PAUSED
    # 2) 非终态下载阶段：historical 别名 downloading 与 aria2 的 active 同义。
    if status in {"active", "downloading"}:
        return PHASE_DOWNLOADING
    if status in {"waiting", "queued", "pending"}:
        return PHASE_QUEUED
    # 3) 下载完成：再按安装收尾状态细分。
    if status == "complete":
        if install_status in {"failed", "gave_up", "error"}:
            return PHASE_INSTALL_FAILED
        # waiting = 下载完成待安装；pending = 尚未开始安装；installing = 安装中。
        # 这三种都不算“已完成”，否则任务中心会在安装完成前显示已完成。
        if install_status in {"installing", "waiting", "pending"}:
            return PHASE_INSTALLING
        return PHASE_COMPLETE
    # 4) 未知/缺失 status：保持向后兼容，不猜测。
    return PHASE_UNKNOWN


def build_task_view(task: Mapping[str, Any], *, now: int | None = None) -> Dict[str, Any]:
    """把单个任务记录转换成任务中心展示结构。

    参数
    ----
    task
        任务字典；所有原始字段原样保留（浅拷贝，不修改入参）。
    now
        可选当前时间戳（UTC epoch 秒）；当前仅作预留，不参与计算。

    返回
    ----
    dict:
        ``原始字段`` +
        ``phase`` / ``title`` / ``percent`` / ``size_bytes`` / ``downloaded_bytes`` /
        ``eta_seconds`` / ``group_total`` / ``group_id`` /
        ``is_active`` / ``is_failed`` / ``is_finished`` /
        ``actions``::

            {"pause": bool, "resume": bool, "retry": bool,
             "fallback_retry": bool, "diagnose": bool, "remove": bool}
    """
    if not isinstance(task, Mapping):
        raise TypeError("task must be a Mapping")
    return _build_view(task, now=now)


def build_task_center(
    tasks: Iterable[Mapping[str, Any]],
    *,
    now: int | None = None,
    recent_limit: int = 20,
) -> Dict[str, Any]:
    """聚合任务中心数据：统计、分组与最近任务。

    参数
    ----
    tasks
        任务字典可迭代对象；非 ``Mapping`` 元素会被忽略（不参与统计）。
    now
        可选当前时间戳（UTC epoch 秒），用作 ``generated_at``；缺省取当前时间。
    recent_limit
        最近完成/移除任务上限，收敛到 1..100，默认 20。

    返回
    ----
    dict:
        ``generated_at``: int
        ``counts``: ``{total, active, failed, downloading, queued, paused,
        installing, error, complete}``
        ``active`` / ``failed`` / ``recent``: 任务视图列表
        ``tasks``: active + failed + recent 的稳定拼接
    """
    generated_at = _now_value(now)
    limit = _recent_limit_value(recent_limit)

    active: List[Dict[str, Any]] = []
    failed: List[Dict[str, Any]] = []
    recent: List[Dict[str, Any]] = []
    total = 0
    # counts 统计全部任务（不受 recent_limit 截断影响）。
    counts = {
        "total": 0,
        "active": 0,
        "failed": 0,
        "downloading": 0,
        "queued": 0,
        "paused": 0,
        "installing": 0,
        "error": 0,
        "complete": 0,
    }
    for item in tasks if tasks is not None else ():
        # 容错：面板缓存可能混入 None / 字符串等非法元素。
        if not isinstance(item, Mapping):
            continue
        view = _build_view(item, now=generated_at)
        total += 1
        phase = view["phase"]
        if phase in _DIRECT_COUNT_PHASES:
            counts[phase] += 1
        if view["is_failed"]:
            failed.append(view)
        elif view["is_finished"]:
            recent.append(view)
        else:
            active.append(view)

    active.sort(key=_active_sort_key)
    failed.sort(key=_updated_sort_key)
    recent.sort(key=_updated_sort_key)
    recent = recent[:limit]

    counts["total"] = total
    counts["active"] = len(active)
    counts["failed"] = len(failed)

    return {
        "generated_at": generated_at,
        "counts": counts,
        "active": active,
        "failed": failed,
        "recent": recent,
        "tasks": active + failed + recent,
    }
