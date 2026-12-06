"""游玩统计 / 周报 / 月报聚合（纯函数模块）。

设计目标
========
供 ``tianyi_service``、面板接口与单元测试复用，只在内存里做聚合：

- **不依赖 Decky**：不 import decky，可在任意 Python 3.8+ 环境导入；
- **纯函数**：不读写文件、不访问网络、不修改入参；
- **JSON-safe**：返回值只含 str / int / list / dict，可直接 ``json.dumps``。

输入
====
``records``
    "已安装游戏记录"列表，兼容 ``tianyi_store.TianyiInstalledGame``（对象）或
    dict；列表元素也可用任意带同名属性的对象。读取字段（dict 键 / 对象属性）::

        game_id
        title | game_title
        platform
        playtime_seconds
        playtime_sessions
        last_played_at | playtime_last_played_at

``sessions``
    可选的游玩会话事件列表；元素可为 :class:`SessionEvent` / dict / 任意带属性的
    对象，字段::

        game_id, title, platform, started_at,
        ended_at 或 duration_seconds

    会话也可以只给 ``started_at``（进行中会话），此时必须传 ``now`` 才能结算时长，
    否则该事件时长为 0、视为无效丢弃。

时间约定
========
- 所有时间戳均为 **UTC epoch 秒**（与 ``tianyi_service`` 的 int(time.time()) 一致）；
  输出时间戳同样是 UTC epoch 秒。
- 周报按 ISO 周聚合：周一 00:00 起，窗口左闭右开 ``[周一, 下周一)``。
- 月报按自然月聚合（UTC），窗口为 ``[当月 1 日, 次月 1 日)``。
- ``now`` 只用于结算进行中会话、防御未来/越界时间戳，不参与历史数据统计。

聚合口径
========
- records 的 ``playtime_*`` 是**历史累计值**；sessions 是**额外**事件（通常是尚未
  并入 records 的最近会话/进行中会话）。``aggregate`` 把两者相加，调用方不要重复
  传同一份数据。
- 同一个 ``game_id`` 的多条安装记录会合并：时长/次数求和、最近游玩取最大值。
- 会话去重键：(game_id, platform, started_at, ended_at, duration_seconds)；
  时长 <= 0 的会话视为无效事件丢弃；单条会话时长上限 12 小时（与
  ``tianyi_service.PLAYTIME_SESSION_MAX_SECONDS`` 一致）。
- 平台名小写化；缺失/空白归入 ``"unknown"``；其余非空值原样保留。
- 周/月报只按**会话**统计（records 只有累计值，无法拆到某天）；records 仅提供
  标题/平台等元数据，以及 "该游戏以前是否玩过" 的旁证（``last_played_at``）。

输出结构
========
``aggregate``::

    {
      "totals": {
        "playtime_seconds": int, "playtime_text": str,
        "games": int,            # 出现过的游戏数（含安装后从未游玩）
        "played_games": int,     # 有时长/次数记录的游戏数
        "sessions": int, "platforms": int, "last_played_at": int,
      },
      "per_game": [{"game_id", "title", "platform", "playtime_seconds",
                    "playtime_sessions", "last_played_at", "playtime_text"}],
      "per_platform": [{"platform", "playtime_seconds", "playtime_sessions",
                        "games", "last_played_at", "playtime_text"}],
      "recent": [...],   # 最近游玩，按 last_played_at 降序
      "top": [...],      # 时长最高的 top_n 个游戏（默认 5）
    }

``weekly_report`` / ``monthly_report``::

    {
      "period": "week" | "month",
      "week_start" / "month_start": "YYYY-MM-DD",
      "week_end" / "month_end": "YYYY-MM-DD",
      "iso_year", "iso_week", "label",       # 周报独有
      "year", "month", "label",              # 月报独有
      "total_seconds": int, "playtime_text": str,
      "total_sessions": int, "game_count": int,
      "most_played": [...],   # 周/月内时长最高的 top_n 个游戏
      "new_games": [...],     # 本周/本月首次游玩（有会话证据）的游戏
      "daily": [{"date", "weekday", "playtime_seconds", "playtime_text",
                 "sessions"}],
    }

典型用法
========
::

    import time
    import playtime_stats

    # 总览：累计记录 + 进行中会话（进行中会话靠 now 结算时长）
    summary = playtime_stats.aggregate(
        installed_games,
        sessions=active_sessions,
        now=int(time.time()),
    )
    summary["totals"]["playtime_text"]   # "12 小时 30 分钟"
    summary["recent"][:5]                # 最近游玩
    summary["top"][0]["game_id"]         # 最常玩

    # 周报/月报：只按会话事件统计，records 提供标题/平台与"以前是否玩过"旁证
    weekly = playtime_stats.weekly_report(installed_games, session_events)
    weekly["most_played"], weekly["new_games"], weekly["daily"]

    month = playtime_stats.monthly_report(installed_games, session_events, "2024-01")
"""

from __future__ import annotations

import datetime as _datetime
import math
import re
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

__all__ = [
    "UNKNOWN_PLATFORM",
    "MAX_SESSION_SECONDS",
    "DEFAULT_TOP_LIMIT",
    "SessionEvent",
    "aggregate",
    "weekly_report",
    "monthly_report",
    "format_duration",
]

#: 平台缺失/空白时使用的桶名。
UNKNOWN_PLATFORM = "unknown"
#: 单条会话时长上限，与 tianyi_service.PLAYTIME_SESSION_MAX_SECONDS 保持一致。
MAX_SESSION_SECONDS = 12 * 3600
#: aggregate / 周报 / 月报默认返回的 top 数量。
DEFAULT_TOP_LIMIT = 5
#: 可接受的时间戳上限（约公元 2999 年），用于防御异常巨大的时间戳。
_MAX_TIMESTAMP = int(
    _datetime.datetime(2999, 12, 31, 23, 59, 59, tzinfo=_datetime.timezone.utc).timestamp()
)
#: 报告窗口起始日上限，保证 "end_day + 1 天" 不会越过 datetime 年份边界。
_MAX_REPORT_START = _datetime.date(3000, 1, 1)

_ISO_WEEK_RE = re.compile(r"^(\d{4})-?W(\d{1,2})$", re.IGNORECASE)
_ISO_MONTH_RE = re.compile(r"^(\d{4})-(\d{1,2})$")


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _safe_int(value: Any, default: int = 0) -> int:
    """宽松转 int；失败回退默认值。"""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _clean_text(value: Any) -> str:
    """转成去首尾空白的字符串（None -> ""）。"""
    if value is None:
        return ""
    return str(value).strip()


def _normalize_platform(value: Any) -> str:
    """平台名规范化：小写、去空白；空值归入 ``unknown``。"""
    text = _clean_text(value).lower()
    return text or UNKNOWN_PLATFORM


def _coerce_seconds(value: Any) -> int:
    """宽松转成非负整数秒；NaN/inf/非法值都按 0 处理。"""
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        return 0
    if not math.isfinite(number):
        return 0
    return max(0, int(number))


def _parse_iso_datetime(text: str) -> Optional[_datetime.datetime]:
    """解析 ISO 日期/时间文本；无时区按 UTC 处理。"""
    candidate = str(text or "").strip()
    if not candidate:
        return None
    if candidate.endswith(("Z", "z")):
        candidate = candidate[:-1] + "+00:00"
    try:
        moment = _datetime.datetime.fromisoformat(candidate)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_datetime.timezone.utc)
    return moment.astimezone(_datetime.timezone.utc)


def _to_epoch_seconds(value: Any, default: int = 0) -> int:
    """把时间戳/日期/ISO 文本/``datetime`` 统一转成 UTC epoch 秒。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, _datetime.datetime):
        moment = value
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_datetime.timezone.utc)
        return int(moment.timestamp())
    if isinstance(value, _datetime.date):
        return int(
            _datetime.datetime(
                value.year, value.month, value.day, tzinfo=_datetime.timezone.utc
            ).timestamp()
        )
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not math.isfinite(value):
            return default
        return int(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return default
        try:
            return int(text)
        except ValueError:
            pass
        try:
            return int(float(text))
        except (TypeError, ValueError, OverflowError):
            pass
        moment = _parse_iso_datetime(text)
        if moment is not None:
            return int(moment.timestamp())
        return default
    return default


def _epoch_to_date(timestamp: int) -> _datetime.date:
    """UTC epoch 秒 -> UTC 日期（防御越界时间戳）。"""
    try:
        return _datetime.datetime.fromtimestamp(
            int(timestamp), tz=_datetime.timezone.utc
        ).date()
    except (OverflowError, OSError, ValueError):
        return _datetime.date(1970, 1, 1)


def _clean_timestamp(value: Any, default: int = 0) -> int:
    """转换时间戳并 clamp 到 [0, _MAX_TIMESTAMP]，异常值/超大值不会让报告崩溃。"""
    return min(max(0, _to_epoch_seconds(value, default)), _MAX_TIMESTAMP)


def _date_to_epoch(day: _datetime.date) -> int:
    """UTC 日期 -> 当天 00:00 的 UTC epoch 秒。"""
    return int(
        _datetime.datetime(day.year, day.month, day.day, tzinfo=_datetime.timezone.utc).timestamp()
    )


def _lookup(source: Any, names: Tuple[str, ...], default: Any = None) -> Any:
    """按候选字段名从 dict / 对象中取值；None 视为缺失继续找下一个别名。"""
    if source is None:
        return default
    if isinstance(source, Mapping):
        for name in names:
            if name in source:
                value = source[name]
                if value is not None:
                    return value
        return default
    for name in names:
        try:
            value = getattr(source, name)
        except AttributeError:
            continue
        if value is not None:
            return value
    return default


def _iter_values(value: Any) -> Iterable[Any]:
    """把 records/sessions 入参安全地变成可迭代对象。"""
    if value is None:
        return ()
    if isinstance(value, Mapping):
        return value.values()
    if isinstance(value, (str, bytes)):
        return ()
    try:
        return iter(value)
    except TypeError:
        return ()


def _parse_now(now: Any) -> Optional[int]:
    """规范化 ``now`` 参数；显式传入非法值时报错，避免静默算错。"""
    if now is None:
        return None
    parsed = _to_epoch_seconds(now, -1)
    if parsed <= 0:
        raise ValueError(f"now 无法解析为时间戳: {now!r}")
    return min(parsed, _MAX_TIMESTAMP)


def _coerce_date(value: Any) -> _datetime.date:
    """把 ``week_start`` / ``month_start`` 的各种写法解析成日期。

    支持 ``date`` / ``datetime`` / int 时间戳 / ``"YYYY-MM-DD"`` /
    ``"YYYY-MM"`` / ``"YYYY-Www"`` / ``"YYYYMMDD"`` / 纯数字时间戳字符串。
    """
    if isinstance(value, _datetime.datetime):
        return value.date()
    if isinstance(value, _datetime.date):
        return value
    if isinstance(value, bool) or value is None:
        raise ValueError(f"无法解析日期: {value!r}")
    if isinstance(value, (int, float)):
        parsed = _to_epoch_seconds(value, -1)
        if parsed < 0:
            raise ValueError(f"无法解析日期: {value!r}")
        return _epoch_to_date(min(parsed, _MAX_TIMESTAMP))

    text = _clean_text(value)
    if not text:
        raise ValueError("日期不能为空")
    week_match = _ISO_WEEK_RE.match(text)
    if week_match:
        try:
            return _datetime.date.fromisocalendar(
                int(week_match.group(1)), int(week_match.group(2)), 1
            )
        except ValueError as exc:
            raise ValueError(f"无法解析日期: {value!r}") from exc
    month_match = _ISO_MONTH_RE.match(text)
    if month_match:
        try:
            return _datetime.date(int(month_match.group(1)), int(month_match.group(2)), 1)
        except ValueError as exc:
            raise ValueError(f"无法解析日期: {value!r}") from exc
    if len(text) == 8 and text.isdigit():
        try:
            return _datetime.date(int(text[:4]), int(text[4:6]), int(text[6:]))
        except ValueError as exc:
            raise ValueError(f"无法解析日期: {value!r}") from exc
    if text.isdigit():
        parsed = _to_epoch_seconds(text, -1)
        if parsed >= 0:
            return _epoch_to_date(min(parsed, _MAX_TIMESTAMP))
    try:
        return _datetime.date.fromisoformat(text[:10])
    except ValueError as exc:
        raise ValueError(f"无法解析日期: {value!r}") from exc


def format_duration(seconds: Any) -> str:
    """把秒数格式化成人类可读文本（与插件现有口径一致）。

    >>> format_duration(0)
    '0 分钟'
    >>> format_duration(90)
    '1 分钟'
    >>> format_duration(3661)
    '1 小时 1 分钟'
    """
    total = _coerce_seconds(seconds)
    hours, remainder = divmod(total, 3600)
    minutes = remainder // 60
    if hours > 0:
        return f"{hours} 小时 {minutes} 分钟"
    if minutes > 0:
        return f"{minutes} 分钟"
    return "0 分钟"


# ---------------------------------------------------------------------------
# 会话事件
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionEvent:
    """一条游玩会话事件。

    仅作为聚合输入；``aggregate`` 会按 ``now`` / 时间戳补全并校验时长，
    因此这里不做 clamp，保持原始数据可追溯。
    """

    game_id: str = ""
    title: str = ""
    platform: str = UNKNOWN_PLATFORM
    started_at: int = 0
    ended_at: int = 0
    duration_seconds: int = 0

    @classmethod
    def from_dict(cls, data: Any) -> "SessionEvent":
        """从 dict / 对象 / ``SessionEvent`` 构造事件。"""
        if isinstance(data, cls):
            return data
        return cls(
            game_id=_clean_text(_lookup(data, ("game_id", "gameId", "id"))),
            title=_clean_text(_lookup(data, ("title", "game_title", "gameTitle"))),
            platform=_normalize_platform(_lookup(data, ("platform",))),
            started_at=_to_epoch_seconds(
                _lookup(data, ("started_at", "startedAt", "start"))
            ),
            ended_at=_to_epoch_seconds(_lookup(data, ("ended_at", "endedAt", "end"))),
            duration_seconds=max(
                0,
                _safe_int(
                    _lookup(data, ("duration_seconds", "durationSeconds", "duration", "seconds")),
                    0,
                ),
            ),
        )

    from_value = from_dict

    def to_dict(self) -> Dict[str, Any]:
        """导出 JSON-safe dict。"""
        return {
            "game_id": self.game_id,
            "title": self.title,
            "platform": self.platform,
            "started_at": self.started_at,
            "ended_at": self.ended_at,
            "duration_seconds": self.duration_seconds,
        }

    as_dict = to_dict


def _resolve_event(event: SessionEvent, now_ts: Optional[int]) -> Optional[Dict[str, Any]]:
    """把会话事件补全为规范形式；无效会话返回 None。"""
    game_id = _clean_text(event.game_id)
    if not game_id:
        return None

    started_at = _clean_timestamp(event.started_at)
    ended_at = _clean_timestamp(event.ended_at)
    explicit_seconds = max(0, _safe_int(event.duration_seconds, 0))

    if explicit_seconds > 0:
        # 显式时长优先（记录端通常已做精确累计）。
        duration = explicit_seconds
        if started_at > 0 and ended_at <= started_at:
            ended_at = started_at + duration
    elif ended_at > started_at > 0:
        duration = ended_at - started_at
    elif started_at > 0 and now_ts is not None and now_ts > started_at:
        # 进行中会话：用 now 结算到当前。
        duration = now_ts - started_at
        ended_at = now_ts
    else:
        duration = 0

    if started_at <= 0 and ended_at > 0 and duration > 0:
        started_at = max(0, ended_at - duration)
    if started_at > 0 and ended_at <= 0 and duration > 0:
        ended_at = started_at + duration

    if duration <= 0:
        return None
    duration = min(duration, MAX_SESSION_SECONDS)

    # 防御未来时间戳 / 用 now 截断越界会话（例如系统时间回拨产生的脏数据）。
    if now_ts is not None:
        if started_at > now_ts:
            return None
        if started_at > 0 and started_at + duration > now_ts:
            duration = now_ts - started_at
            if duration <= 0:
                return None
            ended_at = now_ts

    # 以 duration 为准确认起止时间，保证去重键稳定（不因 ended_at 抖动重复计数）。
    if started_at > 0:
        ended_at = started_at + duration
    elif ended_at > 0:
        started_at = max(0, ended_at - duration)

    event_time = started_at if started_at > 0 else ended_at
    last_played_at = ended_at if ended_at > 0 else event_time
    return {
        "game_id": game_id,
        "title": _clean_text(event.title),
        "platform": _normalize_platform(event.platform),
        "started_at": int(started_at),
        "ended_at": int(ended_at),
        "duration_seconds": int(duration),
        # event_time 用于"按开始时间"归属到某天/某周；last_played_at 用结束时间，
        # 与 tianyi_service 结算会话时把 last_played_at 记为当前时间的口径一致。
        "event_time": int(event_time),
        "last_played_at": int(last_played_at),
    }


def _normalize_sessions(
    sessions: Any, *, now_ts: Optional[int] = None
) -> List[Dict[str, Any]]:
    """规范化会话列表：补全时长、丢弃无效事件、去重，保持输入顺序。"""
    events: List[Dict[str, Any]] = []
    seen = set()
    for raw in _iter_values(sessions):
        if raw is None:
            continue
        event = raw if isinstance(raw, SessionEvent) else SessionEvent.from_dict(raw)
        resolved = _resolve_event(event, now_ts)
        if resolved is None:
            continue
        key = (
            resolved["game_id"],
            resolved["platform"],
            resolved["started_at"],
            resolved["ended_at"],
            resolved["duration_seconds"],
        )
        if key in seen:
            continue
        seen.add(key)
        events.append(resolved)
    return events


# ---------------------------------------------------------------------------
# 安装记录
# ---------------------------------------------------------------------------


def _normalize_records(records: Any) -> Dict[str, Dict[str, Any]]:
    """规范化安装记录，并按 game_id 合并重复安装记录。"""
    games: Dict[str, Dict[str, Any]] = {}
    for raw in _iter_values(records):
        if raw is None:
            continue
        game_id = _clean_text(_lookup(raw, ("game_id", "gameId", "id")))
        if not game_id:
            continue
        title = _clean_text(_lookup(raw, ("title", "game_title", "gameTitle", "name")))
        platform = _normalize_platform(_lookup(raw, ("platform",)))
        seconds = max(
            0,
            _safe_int(
                _lookup(raw, ("playtime_seconds", "playtimeSeconds", "seconds")), 0
            ),
        )
        sessions = max(
            0,
            _safe_int(
                _lookup(raw, ("playtime_sessions", "playtimeSessions", "sessions")), 0
            ),
        )
        last_played = _clean_timestamp(
            _lookup(raw, ("last_played_at", "playtime_last_played_at", "lastPlayedAt"))
        )

        entry = games.get(game_id)
        if entry is None:
            games[game_id] = {
                "game_id": game_id,
                "title": title,
                "platform": platform,
                "playtime_seconds": seconds,
                "playtime_sessions": sessions,
                "last_played_at": last_played,
            }
            continue
        entry["playtime_seconds"] += seconds
        entry["playtime_sessions"] += sessions
        entry["last_played_at"] = max(entry["last_played_at"], last_played)
        if not entry["title"] and title:
            entry["title"] = title
        if entry["platform"] == UNKNOWN_PLATFORM and platform != UNKNOWN_PLATFORM:
            entry["platform"] = platform
    return games


def _apply_event(games: Dict[str, Dict[str, Any]], event: Dict[str, Any]) -> None:
    """把一条已规范的会话事件累加进游戏表。"""
    game_id = event["game_id"]
    entry = games.get(game_id)
    if entry is None:
        entry = {
            "game_id": game_id,
            "title": event["title"],
            "platform": event["platform"],
            "playtime_seconds": 0,
            "playtime_sessions": 0,
            "last_played_at": 0,
        }
        games[game_id] = entry
    entry["playtime_seconds"] += int(event["duration_seconds"])
    entry["playtime_sessions"] += 1
    entry["last_played_at"] = max(
        int(entry["last_played_at"]), int(event["last_played_at"])
    )
    if not entry["title"] and event["title"]:
        entry["title"] = event["title"]
    if entry["platform"] == UNKNOWN_PLATFORM and event["platform"] != UNKNOWN_PLATFORM:
        entry["platform"] = event["platform"]


# ---------------------------------------------------------------------------
# 行构造 / 排序
# ---------------------------------------------------------------------------


def _game_row(entry: Mapping[str, Any]) -> Dict[str, Any]:
    """游戏统计行（JSON-safe）。"""
    seconds = int(entry.get("playtime_seconds", 0) or 0)
    return {
        "game_id": str(entry.get("game_id", "")),
        "title": str(entry.get("title", "") or ""),
        "platform": str(entry.get("platform", UNKNOWN_PLATFORM) or UNKNOWN_PLATFORM),
        "playtime_seconds": seconds,
        "playtime_sessions": int(entry.get("playtime_sessions", 0) or 0),
        "last_played_at": int(entry.get("last_played_at", 0) or 0),
        "playtime_text": format_duration(seconds),
    }


def _sorted_game_rows(
    games: Mapping[str, Mapping[str, Any]],
    *,
    played_only: bool = False,
    limit: Optional[int] = None,
) -> List[Dict[str, Any]]:
    """按时长/次数/最近游玩排序游戏行。"""
    rows = [_game_row(entry) for entry in games.values()]
    if played_only:
        rows = [
            row
            for row in rows
            if row["playtime_seconds"] > 0 or row["playtime_sessions"] > 0
        ]
    rows.sort(
        key=lambda row: (
            -row["playtime_seconds"],
            -row["playtime_sessions"],
            -row["last_played_at"],
            row["game_id"],
        )
    )
    if limit is not None:
        rows = rows[: max(0, int(limit))]
    return rows


def _platform_rows(games: Mapping[str, Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """按平台聚合，按时长降序。"""
    buckets: Dict[str, Dict[str, Any]] = {}
    for entry in games.values():
        platform = _normalize_platform(entry.get("platform"))
        bucket = buckets.get(platform)
        if bucket is None:
            bucket = {
                "platform": platform,
                "playtime_seconds": 0,
                "playtime_sessions": 0,
                "games": 0,
                "last_played_at": 0,
            }
            buckets[platform] = bucket
        bucket["playtime_seconds"] += int(entry.get("playtime_seconds", 0) or 0)
        bucket["playtime_sessions"] += int(entry.get("playtime_sessions", 0) or 0)
        bucket["games"] += 1
        bucket["last_played_at"] = max(
            int(bucket["last_played_at"]), int(entry.get("last_played_at", 0) or 0)
        )

    rows = []
    for bucket in buckets.values():
        rows.append(
            {
                "platform": bucket["platform"],
                "playtime_seconds": int(bucket["playtime_seconds"]),
                "playtime_sessions": int(bucket["playtime_sessions"]),
                "games": int(bucket["games"]),
                "last_played_at": int(bucket["last_played_at"]),
                "playtime_text": format_duration(bucket["playtime_seconds"]),
            }
        )
    rows.sort(
        key=lambda row: (
            -row["playtime_seconds"],
            -row["playtime_sessions"],
            row["platform"],
        )
    )
    return rows


def _clean_limit(value: Any, default: int = DEFAULT_TOP_LIMIT) -> int:
    """规范化 top_n；非法值回退默认。"""
    if value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError, OverflowError):
        return default


# ---------------------------------------------------------------------------
# 聚合入口
# ---------------------------------------------------------------------------


def aggregate(
    records: Any,
    sessions: Any = None,
    *,
    now: Any = None,
    top_n: int = DEFAULT_TOP_LIMIT,
    recent_limit: Optional[int] = None,
) -> Dict[str, Any]:
    """聚合安装记录 + 会话事件，返回总览 / 分游戏 / 分平台 / 最近 / top。

    参数
    ----
    records:
        已安装游戏记录列表（见模块文档），可为空、None、生成器等。
    sessions:
        可选游玩会话事件列表；与 records 的累计值**相加**。
    now:
        当前时间（可选）。传入后可结算只有 ``started_at`` 的进行中会话，并防御
        未来时间戳；不传时进行中会话时长按 0 处理（丢弃）。
    top_n:
        ``top`` 返回的游戏数，默认 5；<= 0 返回空列表。
    recent_limit:
        ``recent`` 返回条数，默认 None 表示全部（仅保留 last_played_at > 0 的游戏）。

    返回结构见模块文档；入参不会被修改。
    """
    now_ts = _parse_now(now)
    games = _normalize_records(records)
    for event in _normalize_sessions(sessions, now_ts=now_ts):
        _apply_event(games, event)

    per_game = _sorted_game_rows(games)
    per_platform = _platform_rows(games)

    recent = [
        row
        for row in _sorted_game_rows(games)
        if row["last_played_at"] > 0
    ]
    recent.sort(
        key=lambda row: (
            -row["last_played_at"],
            -row["playtime_seconds"],
            row["game_id"],
        )
    )
    if recent_limit is not None:
        recent = recent[: _clean_limit(recent_limit, len(recent))]

    top = _sorted_game_rows(games, played_only=True, limit=_clean_limit(top_n))

    total_seconds = sum(int(game["playtime_seconds"]) for game in games.values())
    total_sessions = sum(int(game["playtime_sessions"]) for game in games.values())
    played_games = sum(
        1
        for game in games.values()
        if int(game["playtime_seconds"]) > 0 or int(game["playtime_sessions"]) > 0
    )
    last_played_at = max(
        (int(game["last_played_at"]) for game in games.values()), default=0
    )

    totals = {
        "playtime_seconds": int(total_seconds),
        "playtime_text": format_duration(total_seconds),
        "games": len(games),
        "played_games": int(played_games),
        "sessions": int(total_sessions),
        "platforms": len(per_platform),
        "last_played_at": int(last_played_at),
    }

    return {
        "totals": totals,
        "per_game": per_game,
        "per_platform": per_platform,
        "recent": recent,
        "top": top,
    }


# ---------------------------------------------------------------------------
# 周期报告
# ---------------------------------------------------------------------------


def _latest_played_at(
    games: Mapping[str, Mapping[str, Any]], events: Iterable[Mapping[str, Any]]
) -> int:
    """数据里已知的最近游玩时间（用于推导默认周/月）。"""
    latest = 0
    for game in games.values():
        latest = max(latest, int(game.get("last_played_at", 0) or 0))
    for event in events:
        latest = max(latest, int(event.get("event_time", 0) or 0))
    return latest


def _default_period_day(
    games: Mapping[str, Mapping[str, Any]],
    events: Iterable[Mapping[str, Any]],
    now_ts: Optional[int],
) -> _datetime.date:
    """默认周期：取数据里最近一次游玩所在日；无数据时退回 now / 当前 UTC 日期。"""
    latest = _latest_played_at(games, events)
    if latest <= 0:
        latest = now_ts if now_ts is not None else int(time.time())
    return _epoch_to_date(latest)


def _week_start_of(day: _datetime.date) -> _datetime.date:
    """当天所在 ISO 周的周一。"""
    return day - _datetime.timedelta(days=day.weekday())


def _month_start_of(day: _datetime.date) -> _datetime.date:
    """当天所在自然月的 1 日。"""
    return _datetime.date(day.year, day.month, 1)


def _month_end_of(day: _datetime.date) -> _datetime.date:
    """当天所在自然月的最后一天。"""
    if day.month == 12:
        return _datetime.date(day.year, 12, 31)
    return _datetime.date(day.year, day.month + 1, 1) - _datetime.timedelta(days=1)


def _period_game_meta(
    game_id: str,
    games: Mapping[str, Mapping[str, Any]],
    event: Mapping[str, Any],
) -> Tuple[str, str]:
    """周期统计里的标题/平台：优先安装记录（更权威），缺失时用会话字段。"""
    record = games.get(game_id) or {}
    title = str(record.get("title", "") or "") or str(event.get("title", "") or "")
    platform = _normalize_platform(record.get("platform"))
    if platform == UNKNOWN_PLATFORM:
        platform = _normalize_platform(event.get("platform"))
    return title, platform


def _build_period_report(
    games: Dict[str, Dict[str, Any]],
    events: List[Dict[str, Any]],
    *,
    period: str,
    start_day: _datetime.date,
    top_n: int,
) -> Dict[str, Any]:
    """构造周报/月报公共结构。"""
    start_day = min(start_day, _MAX_REPORT_START)
    if period == "week":
        end_day = start_day + _datetime.timedelta(days=6)
    else:
        end_day = _month_end_of(start_day)
    window_start = _date_to_epoch(start_day)
    window_end = _date_to_epoch(end_day + _datetime.timedelta(days=1))
    days = (end_day - start_day).days + 1

    daily: List[Dict[str, Any]] = []
    for offset in range(days):
        day = start_day + _datetime.timedelta(days=offset)
        daily.append(
            {
                "date": day.isoformat(),
                "weekday": day.weekday(),
                "playtime_seconds": 0,
                "playtime_text": format_duration(0),
                "sessions": 0,
            }
        )

    period_games: Dict[str, Dict[str, Any]] = {}
    for event in events:
        event_time = int(event.get("event_time", 0) or 0)
        if event_time < window_start or event_time >= window_end:
            continue
        game_id = str(event.get("game_id", ""))
        entry = period_games.get(game_id)
        if entry is None:
            title, platform = _period_game_meta(game_id, games, event)
            entry = {
                "game_id": game_id,
                "title": title,
                "platform": platform,
                "playtime_seconds": 0,
                "playtime_sessions": 0,
                "last_played_at": 0,
            }
            period_games[game_id] = entry
        duration = int(event.get("duration_seconds", 0) or 0)
        entry["playtime_seconds"] += duration
        entry["playtime_sessions"] += 1
        played_at = int(event.get("last_played_at", 0) or 0) or event_time
        entry["last_played_at"] = max(entry["last_played_at"], played_at)
        offset = (_epoch_to_date(event_time) - start_day).days
        if 0 <= offset < days:
            daily[offset]["playtime_seconds"] += duration
            daily[offset]["sessions"] += 1

    for row in daily:
        row["playtime_text"] = format_duration(row["playtime_seconds"])

    total_seconds = sum(row["playtime_seconds"] for row in daily)
    total_sessions = sum(row["sessions"] for row in daily)
    most_played = _sorted_game_rows(period_games, played_only=True, limit=top_n)
    new_games = _new_game_rows(games, events, period_games, window_start)

    report: Dict[str, Any] = {"period": period}
    if period == "week":
        iso_year, iso_week, _ = start_day.isocalendar()
        report.update(
            {
                "week_start": start_day.isoformat(),
                "week_end": end_day.isoformat(),
                "iso_year": int(iso_year),
                "iso_week": int(iso_week),
                "label": f"{iso_year}-W{iso_week:02d}",
            }
        )
    else:
        report.update(
            {
                "month_start": start_day.isoformat(),
                "month_end": end_day.isoformat(),
                "year": int(start_day.year),
                "month": int(start_day.month),
                "label": f"{start_day.year:04d}-{start_day.month:02d}",
            }
        )
    report.update(
        {
            "total_seconds": int(total_seconds),
            "playtime_text": format_duration(total_seconds),
            "total_sessions": int(total_sessions),
            "game_count": len(period_games),
            "most_played": most_played,
            "new_games": new_games,
            "daily": daily,
        }
    )
    return report


def _new_game_rows(
    games: Mapping[str, Mapping[str, Any]],
    events: List[Dict[str, Any]],
    period_games: Mapping[str, Mapping[str, Any]],
    window_start: int,
) -> List[Dict[str, Any]]:
    """周期内首次游玩的游戏。

    判定依据（全部是"首次游玩"的证据）：

    1. 该游戏在本周期内有有效会话；
    2. 传入的全部会话里没有更早的记录；
    3. 安装记录的 ``last_played_at`` 不早于本周期（早于则说明之前玩过）。

    注意：没有会话历史时，单靠安装记录无法判断"首次游玩"，所以纯 records
    数据不会产生新增游戏。
    """
    earliest: Dict[str, int] = {}
    for event in events:
        event_time = int(event.get("event_time", 0) or 0)
        if event_time <= 0:
            continue
        game_id = str(event.get("game_id", ""))
        current = earliest.get(game_id)
        if current is None or event_time < current:
            earliest[game_id] = event_time

    rows: List[Dict[str, Any]] = []
    for game_id, entry in period_games.items():
        first_played_at = earliest.get(game_id, 0) or int(entry.get("last_played_at", 0) or 0)
        record = games.get(game_id) or {}
        record_last_played = int(record.get("last_played_at", 0) or 0)
        # 之前玩过的证据：更早的会话，或安装记录里的更早 last_played_at。
        if first_played_at < window_start:
            continue
        if 0 < record_last_played < window_start:
            continue
        if record_last_played > 0 and 0 < record_last_played < first_played_at:
            first_played_at = record_last_played
        if first_played_at < window_start:
            continue
        rows.append(
            {
                "game_id": game_id,
                "title": str(entry.get("title", "") or ""),
                "platform": str(entry.get("platform", UNKNOWN_PLATFORM) or UNKNOWN_PLATFORM),
                "first_played_at": int(first_played_at),
                "playtime_seconds": int(entry.get("playtime_seconds", 0) or 0),
                "playtime_sessions": int(entry.get("playtime_sessions", 0) or 0),
                "playtime_text": format_duration(entry.get("playtime_seconds", 0)),
            }
        )
    rows.sort(key=lambda row: (row["first_played_at"], row["game_id"]))
    return rows


def weekly_report(
    records: Any,
    sessions: Any = None,
    week_start: Any = None,
    *,
    now: Any = None,
    top_n: int = DEFAULT_TOP_LIMIT,
) -> Dict[str, Any]:
    """按 ISO 周（周一为一周第一天）生成周报。

    参数
    ----
    records / sessions:
        同 :func:`aggregate`；周报统计**只来自 sessions**（records 只有累计值，
        无法拆分到具体日期），records 仅用于标题/平台与"新增游戏"判定。
    week_start:
        目标周任意一天；会归一到该天所在 ISO 周的周一。支持 ``date`` /
        ``datetime`` / UTC 时间戳 / ``"YYYY-MM-DD"`` / ``"YYYY-Www"`` 等。
        默认取数据里最近一次游玩所在的周；完全没有数据时取当前 UTC 周。
    now:
        可选当前时间，用于结算进行中会话；不传则进行中会话不计时长。
    top_n:
        ``most_played`` 条数，默认 5。

    返回字段见模块文档。
    """
    now_ts = _parse_now(now)
    games = _normalize_records(records)
    events = _normalize_sessions(sessions, now_ts=now_ts)
    if week_start is None:
        start_day = _week_start_of(_default_period_day(games, events, now_ts))
    else:
        try:
            start_day = _week_start_of(_coerce_date(week_start))
        except ValueError as exc:
            raise ValueError(f"week_start 无效: {week_start!r}") from exc
    return _build_period_report(
        games,
        events,
        period="week",
        start_day=start_day,
        top_n=_clean_limit(top_n),
    )


def monthly_report(
    records: Any,
    sessions: Any = None,
    month_start: Any = None,
    *,
    now: Any = None,
    top_n: int = DEFAULT_TOP_LIMIT,
) -> Dict[str, Any]:
    """按自然月（UTC）生成月报。

    参数
    ----
    month_start:
        目标月内任意一天；会归一到该月 1 日。支持 ``date`` / ``datetime`` /
        UTC 时间戳 / ``"YYYY-MM-DD"`` / ``"YYYY-MM"`` 等。默认取数据里最近一次
        游玩所在的月；完全没有数据时取当前 UTC 月。

    其余参数与返回结构同 :func:`weekly_report`，``daily`` 覆盖整月每一天。
    """
    now_ts = _parse_now(now)
    games = _normalize_records(records)
    events = _normalize_sessions(sessions, now_ts=now_ts)
    if month_start is None:
        start_day = _month_start_of(_default_period_day(games, events, now_ts))
    else:
        try:
            start_day = _month_start_of(_coerce_date(month_start))
        except ValueError as exc:
            raise ValueError(f"month_start 无效: {month_start!r}") from exc
    return _build_period_report(
        games,
        events,
        period="month",
        start_day=start_day,
        top_n=_clean_limit(top_n),
    )
