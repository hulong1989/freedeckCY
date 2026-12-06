"""游玩统计 / 周报 / 月报纯函数模块测试。

全部使用内存数据：不触碰文件、网络与 Decky 运行时。
时间戳统一按 UTC 构造，周窗口以周一为第一天。
"""

from __future__ import annotations

import copy
import datetime as dt
import json
from types import SimpleNamespace

import pytest

from playtime_stats import (
    DEFAULT_TOP_LIMIT,
    MAX_SESSION_SECONDS,
    UNKNOWN_PLATFORM,
    SessionEvent,
    aggregate,
    format_duration,
    monthly_report,
    weekly_report,
)
from tianyi_store import TianyiInstalledGame

UTC = dt.timezone.utc
WEEK_START = int(dt.datetime(2024, 1, 1, tzinfo=UTC).timestamp())  # 2024-01-01 周一


def _ts(
    year: int,
    month: int,
    day: int,
    hour: int = 0,
    minute: int = 0,
    second: int = 0,
) -> int:
    """构造 UTC epoch 秒。"""
    return int(dt.datetime(year, month, day, hour, minute, second, tzinfo=UTC).timestamp())


def _record(
    game_id: str,
    *,
    title: str | None = None,
    platform: str = "pc",
    seconds: int = 0,
    sessions: int = 0,
    last: int = 0,
) -> dict:
    """构造一条已安装记录（字段与 tianyi_store 一致）。"""
    return {
        "game_id": game_id,
        "title": f"游戏-{game_id}" if title is None else title,
        "platform": platform,
        "playtime_seconds": seconds,
        "playtime_sessions": sessions,
        "last_played_at": last,
    }


def _session(
    game_id: str,
    *,
    start: int,
    end: int | None = None,
    duration: int | None = None,
    title: str | None = None,
    platform: str = "pc",
) -> dict:
    """构造一条会话事件。"""
    item = {"game_id": game_id, "platform": platform, "started_at": start}
    if title is not None:
        item["title"] = title
    if end is not None:
        item["ended_at"] = end
    if duration is not None:
        item["duration_seconds"] = duration
    return item


# ---------------------------------------------------------------------------
# format_duration
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("seconds", "expected"),
    [
        (0, "0 分钟"),
        (-120, "0 分钟"),
        (30, "0 分钟"),
        (59.9, "0 分钟"),
        (60, "1 分钟"),
        (90, "1 分钟"),
        (3599, "59 分钟"),
        (3600, "1 小时 0 分钟"),
        (3661, "1 小时 1 分钟"),
        (7200, "2 小时 0 分钟"),
        (86400, "24 小时 0 分钟"),
        ("3600", "1 小时 0 分钟"),
        (3600.9, "1 小时 0 分钟"),
        (None, "0 分钟"),
        ("bad", "0 分钟"),
        (float("nan"), "0 分钟"),
        (float("inf"), "0 分钟"),
    ],
)
def test_format_duration(seconds, expected):
    assert format_duration(seconds) == expected


# ---------------------------------------------------------------------------
# aggregate：空数据 / 单游戏 / 合并
# ---------------------------------------------------------------------------


def test_aggregate_empty_inputs():
    expected = {
        "totals": {
            "playtime_seconds": 0,
            "playtime_text": "0 分钟",
            "games": 0,
            "played_games": 0,
            "sessions": 0,
            "platforms": 0,
            "last_played_at": 0,
        },
        "per_game": [],
        "per_platform": [],
        "recent": [],
        "top": [],
    }
    assert aggregate([]) == expected
    assert aggregate(None) == expected
    for empty in ((), {}, [None], [{}], "bad", 123):
        assert aggregate(empty)["totals"]["games"] == 0
    assert json.loads(json.dumps(aggregate([{"game_id": ""}]), ensure_ascii=False))[
        "totals"
    ]["games"] == 0


def test_aggregate_single_game_from_record():
    last = _ts(2024, 1, 5, 20, 30)
    result = aggregate(
        [
            _record(
                "g1",
                title="塞尔达",
                platform="Switch",
                seconds=3661,
                sessions=2,
                last=last,
            )
        ]
    )

    assert result["totals"] == {
        "playtime_seconds": 3661,
        "playtime_text": "1 小时 1 分钟",
        "games": 1,
        "played_games": 1,
        "sessions": 2,
        "platforms": 1,
        "last_played_at": last,
    }
    row = {
        "game_id": "g1",
        "title": "塞尔达",
        "platform": "switch",
        "playtime_seconds": 3661,
        "playtime_sessions": 2,
        "last_played_at": last,
        "playtime_text": "1 小时 1 分钟",
    }
    assert result["per_game"] == [row]
    assert result["recent"] == [row]
    assert result["top"] == [row]
    assert result["per_platform"] == [
        {
            "platform": "switch",
            "playtime_seconds": 3661,
            "playtime_sessions": 2,
            "games": 1,
            "last_played_at": last,
            "playtime_text": "1 小时 1 分钟",
        }
    ]


def test_aggregate_merges_duplicate_installation_records():
    # 同一游戏装了两份（不同安装目录）：时长/次数求和，最近游玩取最大值。
    result = aggregate(
        [
            _record("g1", title="", platform="pc", seconds=100, sessions=1, last=1000),
            _record(
                "g1", title="塞尔达", platform="switch", seconds=50, sessions=2, last=2000
            ),
        ]
    )
    assert result["totals"]["games"] == 1
    assert result["totals"]["playtime_seconds"] == 150
    assert result["totals"]["sessions"] == 3
    row = result["per_game"][0]
    assert row["title"] == "塞尔达"
    assert row["platform"] == "pc"  # 首条非空平台为准，保持确定性
    assert row["playtime_seconds"] == 150
    assert row["playtime_sessions"] == 3
    assert row["last_played_at"] == 2000


def test_aggregate_includes_installed_but_never_played_games():
    result = aggregate(
        [
            _record("g1", seconds=60, sessions=1, last=1000),
            _record("g2", title="未玩", platform="psp", seconds=0, sessions=0, last=0),
        ]
    )
    assert result["totals"]["games"] == 2
    assert result["totals"]["played_games"] == 1
    assert [row["game_id"] for row in result["per_game"]] == ["g1", "g2"]
    assert [row["game_id"] for row in result["top"]] == ["g1"]
    assert [row["game_id"] for row in result["recent"]] == ["g1"]
    # per_platform 里仍会统计"装了但没玩"的游戏数。
    assert [(row["platform"], row["games"]) for row in result["per_platform"]] == [
        ("pc", 1),
        ("psp", 1),
    ]


# ---------------------------------------------------------------------------
# aggregate：会话事件 / 去重 / now
# ---------------------------------------------------------------------------


def test_aggregate_adds_sessions_and_dedupes_equivalent_events():
    records = [_record("g1", title="A", seconds=100, sessions=1, last=_ts(2024, 1, 2))]
    sessions = [
        # 完全重复的同一会话只算一次。
        _session("g1", start=_ts(2024, 1, 3), end=_ts(2024, 1, 3, 0, 1)),
        _session("g1", start=_ts(2024, 1, 3), end=_ts(2024, 1, 3, 0, 1)),
        # ended_at 与 duration_seconds 等价写法，去重后只算一次。
        _session("g1", start=_ts(2024, 1, 4), duration=30),
        _session("g1", start=_ts(2024, 1, 4), end=_ts(2024, 1, 4, 0, 0, 30)),
        # 开始时间不同 → 是另一次会话。
        _session("g1", start=_ts(2024, 1, 4, 5), duration=30, title="A2", platform="PC"),
        # 只有会话、没有安装记录的游戏也会被统计。
        _session("g2", start=_ts(2024, 1, 5), duration=120, title="B", platform="psp"),
    ]

    result = aggregate(records, sessions)

    assert result["totals"]["playtime_seconds"] == 100 + 60 + 30 + 30 + 120
    assert result["totals"]["sessions"] == 1 + 3 + 1
    assert result["totals"]["games"] == 2
    assert result["totals"]["platforms"] == 2
    g1 = next(row for row in result["per_game"] if row["game_id"] == "g1")
    assert g1["playtime_seconds"] == 220
    assert g1["playtime_sessions"] == 4
    # 最近游玩取会话结束时间（与 service 结算口径一致）。
    assert g1["last_played_at"] == _ts(2024, 1, 4, 5) + 30
    # 最近游玩按 last_played_at 降序。
    assert [row["game_id"] for row in result["recent"]] == ["g2", "g1"]
    assert [row["game_id"] for row in result["top"]] == ["g1", "g2"]


def test_aggregate_active_session_uses_now():
    sessions = [{"game_id": "g1", "started_at": 1000}]
    # 不传 now：进行中会话无法结算，丢弃。
    assert aggregate([], sessions)["totals"] == {
        "playtime_seconds": 0,
        "playtime_text": "0 分钟",
        "games": 0,
        "played_games": 0,
        "sessions": 0,
        "platforms": 0,
        "last_played_at": 0,
    }
    result = aggregate([], sessions, now=1060)
    assert result["totals"]["playtime_seconds"] == 60
    assert result["totals"]["sessions"] == 1
    assert result["per_game"][0]["last_played_at"] == 1060
    # now 支持 datetime。
    assert (
        aggregate(
            [], sessions, now=dt.datetime.fromtimestamp(1060, tz=UTC)
        )["totals"]["playtime_seconds"]
        == 60
    )
    # now 早于开始时间 / 未来时间戳都视为脏数据丢弃。
    assert aggregate([], sessions, now=900)["totals"]["playtime_seconds"] == 0
    assert (
        aggregate(
            [], [{"game_id": "g1", "started_at": 2000, "duration_seconds": 60}], now=1000
        )["totals"]["playtime_seconds"]
        == 0
    )


def test_aggregate_drops_invalid_sessions_and_clamps_values():
    records = [
        _record("g1", title="A", platform="", seconds=-50, sessions=-1, last=-3),
        _record("g2", title="B", platform="psp", seconds="bad", sessions=None, last=None),
        {"game_id": "", "playtime_seconds": 123},
        None,
    ]
    sessions = [
        {"game_id": "g1", "started_at": 2000, "ended_at": 1900},  # 倒序且无时长 → 丢弃
        {"game_id": "g2", "started_at": 2000, "duration_seconds": -5},  # 负时长 → 丢弃
        # 异常超长会话按上限封顶。
        {
            "game_id": "g3",
            "started_at": 2000,
            "duration_seconds": MAX_SESSION_SECONDS * 10,
        },
    ]

    result = aggregate(records, sessions)

    assert result["totals"]["playtime_seconds"] == MAX_SESSION_SECONDS
    assert result["totals"]["sessions"] == 1
    assert result["totals"]["games"] == 3
    assert result["totals"]["played_games"] == 1
    assert all(
        row["playtime_seconds"] == 0 for row in result["per_game"]
        if row["game_id"] in {"g1", "g2"}
    )
    assert all(
        value >= 0
        for row in result["per_game"]
        for key, value in row.items()
        if isinstance(value, int)
    )
    # 字段异常的第一条记录仍有平台/标题元数据，只是数值被 clamp 到 0。
    g1 = next(row for row in result["per_game"] if row["game_id"] == "g1")
    assert (g1["title"], g1["platform"]) == ("A", UNKNOWN_PLATFORM)


def test_aggregate_recent_keeps_zero_duration_played_games():
    # 有 last_played_at 但累计时长为 0 的游戏仍算"最近游玩"（如启动后立即退出）。
    result = aggregate(
        [
            _record("g1", seconds=60, sessions=1, last=1000),
            _record("g2", seconds=0, sessions=0, last=2000),
        ]
    )
    assert [row["game_id"] for row in result["recent"]] == ["g2", "g1"]
    assert [row["game_id"] for row in result["top"]] == ["g1"]


def test_aggregate_counts_sessions_without_timestamps_but_reports_skip_them():
    # 只有 duration_seconds、没有 started_at/ended_at 的会话：总览能统计，
    # 但无法归属到某天/某周，因此周报不纳入。
    sessions = [{"game_id": "g1", "duration_seconds": 60}]
    result = aggregate([], sessions)
    assert result["totals"]["playtime_seconds"] == 60
    assert result["per_game"][0]["last_played_at"] == 0
    assert result["recent"] == []
    report = weekly_report([], sessions, week_start="2024-01-01")
    assert report["total_seconds"] == 0
    assert report["game_count"] == 0


def test_aggregate_platform_buckets_and_unknown():
    result = aggregate(
        [
            _record("g1", platform=" PC ", seconds=30, last=1000),
            _record("g2", platform="", seconds=20, last=2000),
            _record("g3", platform="xbox", seconds=10, last=3000),
            _record("g4", platform="SWITCH", seconds=5, last=4000),
        ]
    )
    assert [row["platform"] for row in result["per_platform"]] == [
        "pc",
        UNKNOWN_PLATFORM,
        "xbox",
        "switch",
    ]
    assert result["totals"]["platforms"] == 4
    assert {row["game_id"]: row["platform"] for row in result["per_game"]} == {
        "g1": "pc",
        "g2": UNKNOWN_PLATFORM,
        "g3": "xbox",
        "g4": "switch",
    }


def test_aggregate_recent_and_top_limits():
    records = [
        _record("g1", seconds=300, sessions=1, last=1000),
        _record("g2", seconds=200, sessions=1, last=4000),
        _record("g3", seconds=100, sessions=1, last=3000),
        _record("g4", seconds=0, sessions=0, last=0),
    ]
    result = aggregate(records, top_n=2, recent_limit=2)
    assert [row["game_id"] for row in result["top"]] == ["g1", "g2"]
    assert [row["game_id"] for row in result["recent"]] == ["g2", "g3"]
    assert aggregate(records, top_n=0)["top"] == []
    assert aggregate(records, top_n=-3)["top"] == []
    assert aggregate(records, recent_limit=0)["recent"] == []
    # 默认 top 数量。
    assert len(aggregate(records)["top"]) == min(DEFAULT_TOP_LIMIT, 3)
    # 时长相同则按游玩次数、最近游玩排序。
    tie = aggregate(
        [
            _record("a", seconds=100, sessions=1, last=1000),
            _record("b", seconds=100, sessions=1, last=2000),
        ]
    )
    assert [row["game_id"] for row in tie["top"]] == ["b", "a"]


# ---------------------------------------------------------------------------
# aggregate：对象入参 / 不可变 / JSON
# ---------------------------------------------------------------------------


def test_aggregate_accepts_record_objects_and_session_events():
    dataclass_record = TianyiInstalledGame(
        game_id="g1",
        game_title="天翼游戏",
        install_path="/tmp/g1",
        source_path="/tmp/g1.zip",
        playtime_seconds=3600,
        playtime_sessions=1,
        playtime_last_played_at=_ts(2024, 1, 5, 20),
        platform="switch",
    )
    namespace_record = SimpleNamespace(
        game_id="g2",
        title="对象游戏",
        platform="gba",
        playtime_seconds=60,
        playtime_sessions=1,
        last_played_at=_ts(2024, 1, 6, 20),
    )
    sessions = [
        SessionEvent(
            game_id="g1",
            platform="switch",
            started_at=_ts(2024, 1, 7),
            ended_at=_ts(2024, 1, 7, 0, 1),
        ),
        SimpleNamespace(
            game_id="g2",
            started_at=_ts(2024, 1, 7, 1),
            duration_seconds=30,
        ),
    ]

    result = aggregate([dataclass_record, namespace_record], sessions)

    assert result["totals"]["playtime_seconds"] == 3600 + 60 + 60 + 30
    rows = {row["game_id"]: row for row in result["per_game"]}
    assert rows["g1"]["title"] == "天翼游戏"
    assert rows["g1"]["platform"] == "switch"
    assert rows["g1"]["playtime_seconds"] == 3660
    assert rows["g2"]["title"] == "对象游戏"
    assert rows["g2"]["platform"] == "gba"
    assert rows["g2"]["playtime_seconds"] == 90


def test_aggregate_does_not_mutate_inputs_and_is_json_safe():
    records = [
        _record("g1", title="A", seconds=100, sessions=1, last=_ts(2024, 1, 3)),
        _record("g2", title="B", platform="psp", seconds=-1, last=-5),
    ]
    sessions = [
        _session("g1", start=_ts(2024, 1, 3), end=_ts(2024, 1, 3, 0, 1)),
        {"game_id": "g2", "started_at": _ts(2024, 1, 4), "duration_seconds": 30},
    ]
    records_before = copy.deepcopy(records)
    sessions_before = copy.deepcopy(sessions)

    result = aggregate(records, sessions)

    assert records == records_before
    assert sessions == sessions_before
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result


def test_aggregate_accepts_service_active_session_shape():
    # tianyi_service._playtime_sessions 里的进行中会话只有这几个字段，
    # 叠在安装记录上时应继承标题/平台并用 now 结算时长。
    record = TianyiInstalledGame(
        game_id="g1",
        game_title="进行中游戏",
        install_path="/tmp/g1",
        source_path="/tmp/g1.zip",
        playtime_seconds=600,
        playtime_sessions=1,
        playtime_last_played_at=_ts(2024, 1, 1),
        platform="switch",
    )
    active_sessions = [
        {
            "game_id": "g1",
            "install_path": "/tmp/g1",
            "app_id": 123456,
            "started_at": _ts(2024, 1, 7, 20),
        }
    ]
    now = _ts(2024, 1, 7, 21)

    result = aggregate([record], active_sessions, now=now)

    assert result["totals"]["playtime_seconds"] == 600 + 3600
    assert result["totals"]["sessions"] == 2
    row = result["per_game"][0]
    assert row["title"] == "进行中游戏"
    assert row["platform"] == "switch"
    assert row["last_played_at"] == now
    # 同样可作为周报输入。
    report = weekly_report([record], active_sessions, week_start="2024-01-01", now=now)
    assert report["total_seconds"] == 3600


def test_session_event_helpers():
    event = SessionEvent.from_value(
        {
            "game_id": " g1 ",
            "game_title": " 游戏 ",
            "platform": "PC",
            "started_at": 100,
            "ended_at": 160,
        }
    )
    assert (event.game_id, event.title, event.platform) == ("g1", "游戏", "pc")
    assert (event.started_at, event.ended_at) == (100, 160)
    assert SessionEvent.from_dict(event) is event
    assert event.as_dict() == event.to_dict()
    assert event.to_dict() == {
        "game_id": "g1",
        "title": "游戏",
        "platform": "pc",
        "started_at": 100,
        "ended_at": 160,
        "duration_seconds": 0,
    }


# ---------------------------------------------------------------------------
# 周报
# ---------------------------------------------------------------------------


def test_weekly_report_boundaries_and_daily_distribution():
    sessions = [
        # 上周日 23:00 → 本周窗口外。
        _session("g1", start=_ts(2023, 12, 31, 23), duration=1800),
        # 窗口起点（周一 00:00:00）计入。
        _session("g1", start=WEEK_START, duration=60),
        # 窗口中间（周三）。
        _session("g2", start=_ts(2024, 1, 3, 12), duration=3600, platform="psp"),
        # 窗口最后一天；跨到下周一也按开始时间整段计入本周。
        _session("g1", start=_ts(2024, 1, 7, 23), duration=1800),
        _session("g1", start=_ts(2024, 1, 7, 23, 30), duration=7200),
        # 下周一 00:00:00 起为下一周。
        _session("g2", start=_ts(2024, 1, 8), duration=600, platform="psp"),
    ]

    report = weekly_report([], sessions, week_start="2024-01-01")

    assert report["period"] == "week"
    assert (report["week_start"], report["week_end"]) == ("2024-01-01", "2024-01-07")
    assert (report["iso_year"], report["iso_week"], report["label"]) == (
        2024,
        1,
        "2024-W01",
    )
    assert report["total_seconds"] == 60 + 3600 + 1800 + 7200
    assert report["playtime_text"] == "3 小时 31 分钟"
    assert report["total_sessions"] == 4
    assert report["game_count"] == 2
    assert [row["game_id"] for row in report["most_played"]] == ["g1", "g2"]
    assert report["most_played"][0]["playtime_seconds"] == 60 + 1800 + 7200

    daily = report["daily"]
    assert len(daily) == 7
    assert [row["date"] for row in daily] == [
        "2024-01-01",
        "2024-01-02",
        "2024-01-03",
        "2024-01-04",
        "2024-01-05",
        "2024-01-06",
        "2024-01-07",
    ]
    assert [row["weekday"] for row in daily] == list(range(7))
    assert [row["playtime_seconds"] for row in daily] == [60, 0, 3600, 0, 0, 0, 9000]
    assert [row["sessions"] for row in daily] == [1, 0, 1, 0, 0, 0, 2]
    assert daily[0]["playtime_text"] == "1 分钟"
    assert sum(row["playtime_seconds"] for row in daily) == report["total_seconds"]
    # 新增游戏：g1 在上周已有会话，不算新增；g2 首次出现在本周。
    assert [row["game_id"] for row in report["new_games"]] == ["g2"]


@pytest.mark.parametrize(
    "week_start",
    [
        dt.date(2024, 1, 1),
        dt.datetime(2024, 1, 3, 15, 30),
        _ts(2024, 1, 1),
        "2024-01-01",
        "2024-01-03",
        "2024-W01",
        "20240101",
    ],
)
def test_weekly_report_accepts_week_start_forms(week_start):
    report = weekly_report([], [], week_start=week_start)
    assert (report["week_start"], report["week_end"]) == ("2024-01-01", "2024-01-07")
    assert report["label"] == "2024-W01"


def test_weekly_report_cross_year_iso_week():
    # 2021-01-01 是周五，属于 ISO 2020-W53（窗口 2020-12-28 ~ 2021-01-03）。
    sessions = [_session("g1", start=_ts(2021, 1, 1, 10), duration=600)]
    report = weekly_report([], sessions, week_start="2021-01-01")
    assert (report["week_start"], report["week_end"]) == ("2020-12-28", "2021-01-03")
    assert (report["iso_year"], report["iso_week"], report["label"]) == (
        2020,
        53,
        "2020-W53",
    )
    assert report["total_seconds"] == 600
    assert report["daily"][4]["date"] == "2021-01-01"
    assert report["daily"][4]["playtime_seconds"] == 600


def test_weekly_report_empty_period():
    report = weekly_report([], [], week_start="2024-01-01")
    assert report["total_seconds"] == 0
    assert report["playtime_text"] == "0 分钟"
    assert report["total_sessions"] == 0
    assert report["game_count"] == 0
    assert report["most_played"] == []
    assert report["new_games"] == []
    assert len(report["daily"]) == 7
    assert all(row["playtime_seconds"] == 0 for row in report["daily"])
    assert json.loads(json.dumps(report, ensure_ascii=False)) == report


def test_weekly_report_defaults_to_latest_played_week():
    records = [_record("g1", seconds=100, sessions=1, last=_ts(2024, 3, 15, 10))]
    sessions = [_session("g1", start=_ts(2024, 3, 13, 10), duration=60)]
    report = weekly_report(records, sessions)
    assert (report["week_start"], report["week_end"]) == ("2024-03-11", "2024-03-17")
    assert report["total_seconds"] == 60
    # 完全没有数据时也能生成结构完整的空周报。
    empty = weekly_report([], [])
    assert len(empty["daily"]) == 7
    assert empty["total_seconds"] == 0


def test_weekly_report_in_progress_session_with_now():
    start = _ts(2024, 1, 3, 12)
    now = _ts(2024, 1, 3, 13)
    sessions = [{"game_id": "g1", "started_at": start}]
    assert weekly_report([], sessions, "2024-01-01")["total_seconds"] == 0
    report = weekly_report([], sessions, "2024-01-01", now=now)
    assert report["total_seconds"] == 3600
    assert report["daily"][2]["playtime_seconds"] == 3600


def test_weekly_report_new_games_need_first_play_evidence():
    sessions = [
        # gA 上周玩过 → 不算新增。
        _session("gA", start=_ts(2023, 12, 25, 10), duration=600),
        _session("gA", start=_ts(2024, 1, 2, 10), duration=600),
        # gB 只有本周记录 → 新增。
        _session("gB", start=_ts(2024, 1, 3, 10), duration=600),
        # gC 安装记录显示上周玩过 → 不算新增。
        _session("gC", start=_ts(2024, 1, 4, 10), duration=600),
        # gD 安装记录的 last_played_at 也在本周，仍是首次可考记录 → 新增。
        _session("gD", start=_ts(2024, 1, 5, 10), duration=600),
    ]
    records = [
        _record("gC", seconds=100, sessions=2, last=_ts(2023, 12, 20)),
        _record("gD", seconds=50, sessions=1, last=_ts(2024, 1, 5, 9)),
        # gE 只有安装记录、没有会话 → 不参与周报统计，也不算新增。
        _record("gE", seconds=10, sessions=1, last=_ts(2024, 1, 6, 10)),
    ]

    report = weekly_report(records, sessions, week_start="2024-01-01")

    assert report["total_seconds"] == 2400
    assert report["game_count"] == 4
    new_games = {row["game_id"]: row for row in report["new_games"]}
    assert sorted(new_games) == ["gB", "gD"]
    assert new_games["gB"]["first_played_at"] == _ts(2024, 1, 3, 10)
    # 标题/平台优先取安装记录，first_played_at 取更早的已知时间。
    assert new_games["gD"]["title"] == "游戏-gD"
    assert new_games["gD"]["first_played_at"] == _ts(2024, 1, 5, 9)
    assert [row["game_id"] for row in report["new_games"]] == ["gB", "gD"]


def test_weekly_report_most_played_uses_record_metadata_and_top_n():
    sessions = [
        _session("g1", start=WEEK_START, duration=3600, title="会话标题", platform="pc"),
        _session("g2", start=WEEK_START, duration=1800),
        _session("g3", start=WEEK_START, duration=600),
    ]
    records = [_record("g1", title="记录标题", platform="switch")]
    report = weekly_report(records, sessions, week_start=WEEK_START, top_n=2)
    assert [row["game_id"] for row in report["most_played"]] == ["g1", "g2"]
    assert report["most_played"][0]["title"] == "记录标题"
    assert report["most_played"][0]["platform"] == "switch"
    assert report["most_played"][0]["playtime_text"] == "1 小时 0 分钟"
    assert weekly_report(records, sessions, week_start=WEEK_START, top_n=0)[
        "most_played"
    ] == []


# ---------------------------------------------------------------------------
# 月报
# ---------------------------------------------------------------------------


def test_monthly_report_boundaries_and_daily_distribution():
    sessions = [
        _session("g1", start=_ts(2023, 12, 31, 23, 59, 59), duration=600),
        _session("g1", start=_ts(2024, 1, 1), duration=600),
        _session("g2", start=_ts(2024, 1, 31, 23, 59, 59), duration=1200),
        _session("g2", start=_ts(2024, 2, 1), duration=600),
    ]
    report = monthly_report([], sessions, month_start=dt.date(2024, 1, 15))

    assert report["period"] == "month"
    assert (report["month_start"], report["month_end"]) == ("2024-01-01", "2024-01-31")
    assert (report["year"], report["month"], report["label"]) == (2024, 1, "2024-01")
    assert report["total_seconds"] == 1800
    assert report["total_sessions"] == 2
    assert report["game_count"] == 2
    assert len(report["daily"]) == 31
    assert report["daily"][0] == {
        "date": "2024-01-01",
        "weekday": 0,
        "playtime_seconds": 600,
        "playtime_text": "10 分钟",
        "sessions": 1,
    }
    assert report["daily"][30]["playtime_seconds"] == 1200
    assert report["daily"][30]["date"] == "2024-01-31"
    assert sum(row["playtime_seconds"] for row in report["daily"]) == 1800
    assert [row["game_id"] for row in report["most_played"]] == ["g2", "g1"]


@pytest.mark.parametrize(
    "month_start",
    [dt.date(2024, 1, 15), "2024-01", "2024-01-15", _ts(2024, 1, 15), "20240115"],
)
def test_monthly_report_accepts_month_start_forms(month_start):
    report = monthly_report([], [], month_start=month_start)
    assert (report["month_start"], report["month_end"]) == ("2024-01-01", "2024-01-31")
    assert report["label"] == "2024-01"


def test_monthly_report_leap_february_and_non_leap_february():
    leap_sessions = [_session("g1", start=_ts(2024, 2, 29, 12), duration=600)]
    leap = monthly_report([], leap_sessions, month_start="2024-02-10")
    assert (leap["month_start"], leap["month_end"]) == ("2024-02-01", "2024-02-29")
    assert len(leap["daily"]) == 29
    assert leap["daily"][28]["date"] == "2024-02-29"
    assert leap["daily"][28]["playtime_seconds"] == 600

    non_leap = monthly_report([], [], month_start="2023-02-10")
    assert non_leap["month_end"] == "2023-02-28"
    assert len(non_leap["daily"]) == 28


def test_monthly_report_defaults_to_latest_played_month():
    records = [_record("g1", seconds=100, sessions=1, last=_ts(2024, 3, 15, 10))]
    sessions = [_session("g1", start=_ts(2024, 3, 13, 10), duration=60)]
    report = monthly_report(records, sessions)
    assert (report["month_start"], report["month_end"]) == ("2024-03-01", "2024-03-31")
    assert report["total_seconds"] == 60
    empty = monthly_report([], [])
    assert len(empty["daily"]) in (28, 29, 30, 31)
    assert empty["total_seconds"] == 0


# ---------------------------------------------------------------------------
# 报告通用：JSON-safe / 入参校验
# ---------------------------------------------------------------------------


def test_reports_are_json_safe_and_do_not_mutate_inputs():
    records = [_record("g1", title="A", seconds=100, sessions=1, last=_ts(2024, 1, 3))]
    sessions = [
        _session("g1", start=_ts(2024, 1, 3, 10), duration=600),
        {"game_id": "g2", "started_at": _ts(2024, 1, 4, 10), "duration_seconds": 30},
    ]
    records_before = copy.deepcopy(records)
    sessions_before = copy.deepcopy(sessions)

    for report in (
        weekly_report(records, sessions, week_start="2024-01-01"),
        monthly_report(records, sessions, month_start="2024-01-01"),
    ):
        assert records == records_before
        assert sessions == sessions_before
        assert json.loads(json.dumps(report, ensure_ascii=False)) == report
        assert isinstance(report["total_seconds"], int)
        assert isinstance(report["daily"], list)
        assert all(isinstance(row["date"], str) for row in report["daily"])
        assert all(isinstance(row["playtime_seconds"], int) for row in report["daily"])


def test_huge_or_invalid_timestamps_do_not_break_reports():
    # 脏数据（2**63 级别的"时间戳"）不应让日期换算溢出。
    records = [_record("g1", seconds=60, sessions=1, last=2**63)]
    sessions = [
        {"game_id": "g1", "started_at": 2**63, "duration_seconds": 60},
        {"game_id": "g1", "started_at": -(2**63), "ended_at": -(2**63) + 10},
    ]
    result = aggregate(records, sessions)
    assert json.loads(json.dumps(result, ensure_ascii=False)) == result
    report = weekly_report(records, sessions)
    assert len(report["daily"]) == 7
    monthly = monthly_report(records, sessions, month_start=dt.date(9999, 12, 31))
    # 报告窗口被 clamp 到安全年份，仍能输出完整结构。
    assert monthly["month_start"] == "3000-01-01"
    assert len(monthly["daily"]) == 31


@pytest.mark.parametrize(
    ("func", "args", "kwargs"),
    [
        (weekly_report, ([], []), {"week_start": "not-a-date"}),
        (weekly_report, ([], []), {"week_start": ""}),
        (monthly_report, ([], []), {"month_start": "2024-13"}),
        (monthly_report, ([], []), {"month_start": "not-a-date"}),
        (aggregate, ([], []), {"now": "not-a-time"}),
    ],
)
def test_invalid_time_arguments_raise_value_error(func, args, kwargs):
    with pytest.raises(ValueError):
        func(*args, **kwargs)
