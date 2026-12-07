"""原生任务中心纯函数模块测试。

全部使用内存字典：不触碰文件、网络与 Decky 运行时；
时间戳使用固定 epoch 秒，保证排序断言稳定可复现。
"""

from __future__ import annotations

import copy
import json
import time

import pytest

from task_center import (
    PHASE_COMPLETE,
    PHASE_DOWNLOADING,
    PHASE_ERROR,
    PHASE_INSTALL_FAILED,
    PHASE_INSTALLING,
    PHASE_PAUSED,
    PHASE_QUEUED,
    PHASE_REMOVED,
    PHASE_UNKNOWN,
    build_task_center,
    build_task_view,
    normalize_phase,
)

ALL_PHASES = frozenset({
    PHASE_DOWNLOADING,
    PHASE_QUEUED,
    PHASE_PAUSED,
    PHASE_INSTALLING,
    PHASE_COMPLETE,
    PHASE_INSTALL_FAILED,
    PHASE_ERROR,
    PHASE_REMOVED,
    PHASE_UNKNOWN,
})

EMPTY_COUNTS = {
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


def _task(task_id: str = "t1", **overrides) -> dict:
    """构造与 ``tianyi_service._task_to_view`` 同构的任务字典。"""
    item = {
        "task_id": task_id,
        "game_id": f"game-{task_id}",
        "game_title": f"Game {task_id}",
        "file_name": f"{task_id}.zip",
        "status": "active",
        "progress": 12.5,
        "speed": 1024,
        "error_reason": "",
        "install_status": "pending",
        "install_message": "",
        "installed_path": "",
        "post_processed": False,
        "platform": "pc",
        "updated_at": 1_000,
    }
    item.update(overrides)
    return item


def _ids(center: dict, group: str) -> list:
    """取某个分组内任务的 task_id 序列。"""
    return [item["task_id"] for item in center[group]]


# ---------------------------------------------------------------------------
# 阶段常量
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("constant", "literal"),
    [
        (PHASE_DOWNLOADING, "downloading"),
        (PHASE_QUEUED, "queued"),
        (PHASE_PAUSED, "paused"),
        (PHASE_INSTALLING, "installing"),
        (PHASE_COMPLETE, "complete"),
        (PHASE_INSTALL_FAILED, "install_failed"),
        (PHASE_ERROR, "error"),
        (PHASE_REMOVED, "removed"),
        (PHASE_UNKNOWN, "unknown"),
    ],
)
def test_phase_constants_use_stable_literals(constant: str, literal: str) -> None:
    """阶段常量字面量固定：前端/RPC 直接按字符串比较，不能随版本漂移。"""
    assert constant == literal


# ---------------------------------------------------------------------------
# normalize_phase：下载状态映射
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("status", "expected"),
    [
        ("removed", PHASE_REMOVED),
        ("error", PHASE_ERROR),
        ("paused", PHASE_PAUSED),
        ("active", PHASE_DOWNLOADING),
        ("downloading", PHASE_DOWNLOADING),
        ("waiting", PHASE_QUEUED),
        ("queued", PHASE_QUEUED),
        ("pending", PHASE_QUEUED),
        # 下载完成但安装仍 pending（_task 默认 install_status=pending）→ 安装中。
        ("complete", PHASE_INSTALLING),
    ],
)
def test_normalize_phase_maps_download_statuses(status: str, expected: str) -> None:
    """tianyi_service 里出现过的下载状态都能映射到唯一阶段。"""
    assert normalize_phase(_task(status=status)) == expected


@pytest.mark.parametrize(
    ("install_status", "expected"),
    [
        ("failed", PHASE_INSTALL_FAILED),
        ("gave_up", PHASE_INSTALL_FAILED),
        ("error", PHASE_INSTALL_FAILED),
        ("installing", PHASE_INSTALLING),
        ("installed", PHASE_COMPLETE),
        ("pending", PHASE_INSTALLING),
        ("waiting", PHASE_INSTALLING),
        ("bundled", PHASE_COMPLETE),
        ("", PHASE_COMPLETE),
        (None, PHASE_COMPLETE),
    ],
)
def test_normalize_phase_complete_with_install_status(install_status, expected: str) -> None:
    """下载完成后按安装收尾状态细分：安装失败/安装中/已完成。"""
    task = _task(status="complete", install_status=install_status)
    assert normalize_phase(task) == expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"status": "active", "install_status": "failed"}, PHASE_DOWNLOADING),
        ({"status": "downloading", "install_status": "installing"}, PHASE_DOWNLOADING),
        ({"status": "paused", "install_status": "installing"}, PHASE_PAUSED),
        ({"status": "error", "install_status": "installing"}, PHASE_ERROR),
        ({"status": "waiting", "install_status": "gave_up"}, PHASE_QUEUED),
        ({"status": "removed", "install_status": "installing"}, PHASE_REMOVED),
    ],
)
def test_normalize_phase_status_wins_over_install_status(overrides: dict, expected: str) -> None:
    """status 优先级高于 install_status，避免残留安装状态污染下载阶段。"""
    assert normalize_phase(_task(**overrides)) == expected


def test_normalize_phase_handles_case_and_whitespace() -> None:
    """大小写/首尾空白不影响映射结果。"""
    assert normalize_phase({"status": " COMPLETE ", "install_status": " Gave_Up "}) == PHASE_INSTALL_FAILED
    assert normalize_phase({"status": " Removed "}) == PHASE_REMOVED
    assert normalize_phase({"status": "Active"}) == PHASE_DOWNLOADING


@pytest.mark.parametrize(
    "task",
    [
        {},
        {"status": None},
        {"status": ""},
        {"status": 123},
        {"status": ["active"]},
        {"status": "active", "install_status": {"x": 1}},
        {"install_status": "failed"},
        {"status": "mystery"},
        # 历史状态 "failed" 不在 tianyi_service 的 status 枚举里：按规则归 unknown。
        {"status": "failed"},
        None,
        42,
    ],
)
def test_normalize_phase_never_raises(task) -> None:
    """缺失/异常/非 Mapping 输入只回退到合法阶段，绝不抛异常。"""
    phase = normalize_phase(task)
    assert phase in ALL_PHASES


# ---------------------------------------------------------------------------
# build_task_view：保留字段 + 展示字段
# ---------------------------------------------------------------------------


def test_build_task_view_preserves_all_original_fields() -> None:
    """原始字段全部保留（浅拷贝），且不修改入参。"""
    task = _task(
        "t1",
        status="downloading",
        progress=48.26,
        custom_field={"k": [1, 2]},
        updated_at=1234,
    )
    snapshot = copy.deepcopy(task)
    view = build_task_view(task)

    for key, value in snapshot.items():
        assert view[key] == value
    assert task == snapshot  # 入参没有被写入
    assert view["phase"] == PHASE_DOWNLOADING
    assert view["percent"] == 48.3
    assert set(view) == set(snapshot) | {
        "phase",
        "title",
        "percent",
        "size_bytes",
        "downloaded_bytes",
        "eta_seconds",
        "group_total",
        "group_id",
        "is_active",
        "is_failed",
        "is_finished",
        "actions",
    }


def test_build_task_view_accepts_now_keyword() -> None:
    """now 关键字参数被接受（当前仅预留，不影响输出）。"""
    view = build_task_view(_task("n1"), now=1234567890)
    assert view["task_id"] == "n1"
    assert view["percent"] == 12.5


def test_build_task_view_size_downloaded_and_eta() -> None:
    """按 file_size/progress/speed 计算已下载量与剩余秒数；完成态不再估算。"""
    active = build_task_view(
        _task("s1", status="downloading", progress=25, file_size=1000, speed=100)
    )
    assert active["size_bytes"] == 1000
    assert active["downloaded_bytes"] == 250
    assert active["eta_seconds"] == 8

    waiting = build_task_view(
        _task("s2", status="waiting", progress=0, file_size=500, speed=0)
    )
    assert waiting["downloaded_bytes"] == 0
    assert waiting["eta_seconds"] is None

    done = build_task_view(
        _task("s3", status="complete", install_status="installed", progress=100, file_size=1000)
    )
    assert done["downloaded_bytes"] == 1000
    assert done["eta_seconds"] is None


def test_build_task_view_group_metadata() -> None:
    """分卷任务保留 group_id/group_total，并规范化为非负整数。"""
    view = build_task_view(_task("g1", group_id="grp-1", group_total="3"))
    assert view["group_id"] == "grp-1"
    assert view["group_total"] == 3
    assert build_task_view(_task("g2", group_total=-1))["group_total"] == 0


@pytest.mark.parametrize(
    ("overrides", "expected_title"),
    [
        ({"game_title": "My Game", "file_name": "x.zip", "game_id": "g1"}, "My Game"),
        ({"game_title": "", "file_name": "x.zip", "game_id": "g1"}, "x.zip"),
        ({"game_title": "   ", "file_name": "y.zip", "game_id": "g1"}, "y.zip"),
        ({"game_title": None, "file_name": "", "game_id": "g1"}, "g1"),
        ({"game_title": "", "file_name": "", "game_id": ""}, "task"),
    ],
)
def test_build_task_view_title_fallback_chain(overrides: dict, expected_title: str) -> None:
    """标题兜底顺序：game_title -> file_name -> game_id -> 'task'。"""
    task = {"status": "waiting", "progress": 0, **overrides}
    assert build_task_view(task)["title"] == expected_title


@pytest.mark.parametrize(
    ("progress", "expected"),
    [
        (45.67, 45.7),
        (12.5, 12.5),
        (0, 0.0),
        (-30, 0.0),
        (150, 100.0),
        (99.96, 100.0),
        (None, 0.0),
        ("42.5", 42.5),
        (" 42.56 ", 42.6),
        ("not-a-number", 0.0),
        (float("nan"), 0.0),
        (float("inf"), 100.0),
        (float("-inf"), 0.0),
        (True, 1.0),
    ],
)
def test_build_task_view_percent_clamped_and_rounded(progress, expected: float) -> None:
    """percent 收敛到 0..100 并保留 1 位小数；NaN/负值/非法值按 0。"""
    assert build_task_view(_task(progress=progress))["percent"] == expected


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        (
            {"status": "downloading"},
            {"pause": True, "resume": False, "retry": False, "remove": True},
        ),
        (
            {"status": "waiting"},
            {"pause": True, "resume": False, "retry": False, "remove": True},
        ),
        (
            {"status": "paused"},
            {"pause": False, "resume": True, "retry": False, "remove": True},
        ),
        (
            {"status": "complete", "install_status": "installing"},
            {"pause": False, "resume": False, "retry": False, "remove": True},
        ),
        (
            {"status": "error"},
            {"pause": False, "resume": False, "retry": True, "remove": True},
        ),
        (
            {"status": "complete", "install_status": "failed"},
            {"pause": False, "resume": False, "retry": True, "remove": True},
        ),
        (
            {"status": "complete", "install_status": "gave_up"},
            {"pause": False, "resume": False, "retry": True, "remove": True},
        ),
        (
            {"status": "complete", "install_status": "installed"},
            {"pause": False, "resume": False, "retry": False, "remove": True},
        ),
        (
            {"status": "removed"},
            {"pause": False, "resume": False, "retry": False, "remove": False},
        ),
        (
            {"status": "mystery"},
            {"pause": False, "resume": False, "retry": False, "remove": True},
        ),
    ],
)
def test_build_task_view_action_flags(overrides: dict, expected: dict) -> None:
    """操作按钮严格按阶段给出；失败任务额外开放换源重试与诊断。"""
    expected = {
        **expected,
        "fallback_retry": expected["retry"],
        "diagnose": expected["retry"],
    }
    assert build_task_view(_task(**overrides))["actions"] == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"status": "downloading"},
        {"status": "waiting"},
        {"status": "paused"},
        {"status": "complete", "install_status": "installing"},
        {"status": "mystery"},
        {"status": "error"},
        {"status": "complete", "install_status": "failed"},
        {"status": "complete", "install_status": "gave_up"},
        {"status": "complete", "install_status": "installed"},
        {"status": "removed"},
    ],
)
def test_task_view_flags_partition(overrides: dict) -> None:
    """is_active / is_failed / is_finished 三选一，与三组划分一一对应。"""
    view = build_task_view(_task(**overrides))
    flags = (view["is_active"], view["is_failed"], view["is_finished"])
    assert sum(1 for flag in flags if flag) == 1


def test_build_task_view_missing_fields_defaults() -> None:
    """空字典：兜底标题/阶段/进度，且不臆造原始字段。"""
    view = build_task_view({})
    assert view["phase"] == PHASE_UNKNOWN
    assert view["title"] == "task"
    assert view["percent"] == 0.0
    # 阶段未知按“非终态”处理，归入 active 组。
    assert view["is_active"] is True
    assert view["is_failed"] is False
    assert view["is_finished"] is False
    assert view["actions"] == {
        "pause": False,
        "resume": False,
        "retry": False,
        "fallback_retry": False,
        "diagnose": False,
        "remove": True,
    }
    assert set(view) == {
        "phase",
        "title",
        "percent",
        "size_bytes",
        "downloaded_bytes",
        "eta_seconds",
        "group_total",
        "group_id",
        "is_active",
        "is_failed",
        "is_finished",
        "actions",
    }
    assert view["size_bytes"] == 0
    assert view["downloaded_bytes"] == 0
    assert view["eta_seconds"] is None
    assert view["group_total"] == 0
    assert view["group_id"] == ""


# ---------------------------------------------------------------------------
# build_task_center：统计 / 分组 / 排序 / 截断
# ---------------------------------------------------------------------------


def test_build_task_center_empty_input() -> None:
    """空输入返回全 0 统计与空列表。"""
    center = build_task_center([], now=1700000000)
    assert set(center) == {"generated_at", "counts", "active", "failed", "recent", "tasks"}
    assert center["generated_at"] == 1700000000
    assert center["counts"] == EMPTY_COUNTS
    assert center["active"] == []
    assert center["failed"] == []
    assert center["recent"] == []
    assert center["tasks"] == []


def test_build_task_center_counts_mixed_tasks() -> None:
    """统计口径：total/active/各阶段计数。"""
    tasks = [
        _task("t-download", status="downloading"),
        _task("t-waiting", status="waiting"),
        _task("t-paused", status="paused"),
        _task("t-installing", status="complete", install_status="installing"),
        _task("t-error", status="error"),
        _task("t-install-failed", status="complete", install_status="failed"),
        _task("t-complete", status="complete", install_status="installed"),
        _task("t-removed", status="removed"),
        _task("t-unknown", status="mystery"),
    ]
    center = build_task_center(tasks, now=1700000000)
    assert center["counts"] == {
        "total": 9,
        "active": 5,
        "failed": 2,
        "downloading": 1,
        "queued": 1,
        "paused": 1,
        "installing": 1,
        "error": 1,
        "complete": 1,
    }
    assert len(center["active"]) == 5
    assert len(center["failed"]) == 2
    assert len(center["recent"]) == 2
    assert len(center["tasks"]) == 9


def test_build_task_center_counts_not_limited_by_recent_limit() -> None:
    """counts 统计全部任务，不受 recent_limit 截断影响。"""
    tasks = [
        _task(f"c{i:02d}", status="complete", install_status="installed", updated_at=i)
        for i in range(30)
    ]
    center = build_task_center(tasks, now=0, recent_limit=3)
    assert center["counts"]["total"] == 30
    assert center["counts"]["complete"] == 30
    assert len(center["recent"]) == 3
    assert len(center["tasks"]) == 3


def test_build_task_center_active_ordering() -> None:
    """active 组：updated_at 降序，同一时间按 task_id 升序。"""
    tasks = [
        _task("t-old", status="downloading", updated_at=100),
        _task("t-new", status="waiting", updated_at=300),
        _task("t-mid", status="paused", updated_at=200),
        _task("t-tie-b", status="downloading", updated_at=300),
        _task("t-tie-a", status="downloading", updated_at=300),
    ]
    center = build_task_center(tasks, now=0)
    assert _ids(center, "active") == ["t-new", "t-tie-a", "t-tie-b", "t-mid", "t-old"]


def test_build_task_center_failed_and_recent_ordering() -> None:
    """failed / recent 组均按 updated_at 降序；tasks 为三段稳定拼接。"""
    tasks = [
        _task("f-mid", status="error", updated_at=200),
        _task("f-new", status="complete", install_status="gave_up", updated_at=300),
        _task("f-old", status="complete", install_status="failed", updated_at=100),
        _task("r-mid", status="complete", install_status="installed", updated_at=200),
        _task("r-new", status="removed", updated_at=300),
        _task("r-old", status="complete", install_status="installed", updated_at=100),
    ]
    center = build_task_center(tasks, now=0)
    assert _ids(center, "failed") == ["f-new", "f-mid", "f-old"]
    assert _ids(center, "recent") == ["r-new", "r-mid", "r-old"]
    assert _ids(center, "tasks") == [
        "f-new",
        "f-mid",
        "f-old",
        "r-new",
        "r-mid",
        "r-old",
    ]


def test_build_task_center_stable_for_equal_timestamps() -> None:
    """failed 组同一 updated_at 时保持输入顺序（稳定排序）。"""
    tasks = [
        _task("b", status="error", updated_at=500),
        _task("a", status="error", updated_at=500),
    ]
    center = build_task_center(tasks, now=0)
    assert _ids(center, "failed") == ["b", "a"]


def test_build_task_center_tasks_grouping_and_view_shape() -> None:
    """tasks = active + failed + recent；元素是完整的任务视图。"""
    tasks = [
        _task("active-1", status="downloading", updated_at=10),
        _task("failed-1", status="error", updated_at=20),
        _task("complete-1", status="complete", install_status="installed", updated_at=30),
        _task("removed-1", status="removed", updated_at=40),
    ]
    center = build_task_center(tasks, now=0)
    assert _ids(center, "tasks") == ["active-1", "failed-1", "removed-1", "complete-1"]
    for view in center["tasks"]:
        assert {
            "phase",
            "title",
            "percent",
            "is_active",
            "is_failed",
            "is_finished",
            "actions",
        } <= set(view)
    for view in center["active"]:
        assert view["is_active"] and not view["is_failed"] and not view["is_finished"]
    for view in center["failed"]:
        assert view["is_failed"] and not view["is_active"] and not view["is_finished"]
    for view in center["recent"]:
        assert view["is_finished"] and not view["is_active"] and not view["is_failed"]


@pytest.mark.parametrize(
    ("recent_limit", "expected"),
    [
        (1, 1),
        (10, 10),
        (20, 20),
        (0, 1),
        (-5, 1),
        (100, 30),
        (500, 30),
        ("7", 7),
        ("oops", 20),
        (None, 20),
    ],
)
def test_build_task_center_recent_limit(recent_limit, expected: int) -> None:
    """recent_limit 收敛到 1..100（非法值回退 20），只截断 recent。"""
    tasks = [
        _task(f"c{i:02d}", status="complete", install_status="installed", updated_at=i)
        for i in range(30)
    ]
    center = build_task_center(tasks, now=0, recent_limit=recent_limit)
    assert len(center["recent"]) == expected
    assert len(center["tasks"]) == expected
    assert center["recent"][0]["task_id"] == "c29"  # 最新的在前


def test_build_task_center_default_recent_limit_is_20() -> None:
    """不传 recent_limit 时默认 20。"""
    tasks = [
        _task(f"c{i:02d}", status="complete", install_status="installed", updated_at=i)
        for i in range(25)
    ]
    center = build_task_center(tasks, now=0)
    assert len(center["recent"]) == 20


def test_build_task_center_ignores_non_mapping_entries() -> None:
    """迭代里混入 None/字符串/数字/列表时跳过，不参与统计。"""
    tasks = [None, "x", 3, ["y"], _task("only", status="downloading")]
    center = build_task_center(tasks, now=0)
    assert center["counts"]["total"] == 1
    assert _ids(center, "tasks") == ["only"]


def test_build_task_center_accepts_generator_and_none() -> None:
    """任务集合可以是生成器；None 按空集合处理。"""
    generated = (_task(f"g{i}", status="downloading") for i in range(3))
    center = build_task_center(generated, now=0)
    assert center["counts"]["total"] == 3
    assert build_task_center(None, now=0)["counts"] == EMPTY_COUNTS


def test_build_task_center_keeps_duplicate_task_ids() -> None:
    """重复 task_id 不丢数据：全部保留，按 updated_at 降序稳定排列。"""
    tasks = [
        _task("dup", status="downloading", updated_at=100, game_title="First"),
        _task("dup", status="paused", updated_at=200, game_title="Second"),
    ]
    center = build_task_center(tasks, now=0)
    assert center["counts"]["total"] == 2
    assert [item["game_title"] for item in center["active"]] == ["Second", "First"]
    assert len(center["tasks"]) == 2


def test_build_task_center_missing_and_negative_fields() -> None:
    """缺失/负数字段不抛异常：updated_at 缺失按 0，负数正常参与降序。"""
    tasks = [
        {"task_id": "sparse", "status": "waiting", "progress": -10, "updated_at": -5},
        {"task_id": "older", "status": "downloading"},
    ]
    center = build_task_center(tasks, now=-1)
    assert center["generated_at"] == -1
    assert center["counts"]["total"] == 2
    assert _ids(center, "active") == ["older", "sparse"]
    assert center["active"][0]["percent"] == 0.0
    assert center["active"][1]["percent"] == 0.0
    assert center["active"][1]["title"] == "task"


def test_build_task_center_generated_at() -> None:
    """generated_at 直接使用传入的 now；缺省时取当前时间。"""
    assert build_task_center([], now=1700000000)["generated_at"] == 1700000000
    assert build_task_center([], now=0)["generated_at"] == 0
    center = build_task_center([])
    assert isinstance(center["generated_at"], int)
    assert abs(center["generated_at"] - int(time.time())) <= 5


def test_build_task_center_output_is_json_serializable() -> None:
    """聚合结果可以直接 json.dumps（RPC 返回 JSON）。"""
    tasks = [
        _task("j1", status="downloading", progress=33.3),
        _task("j2", status="complete", install_status="failed"),
    ]
    center = build_task_center(tasks, now=1700000000)
    payload = json.loads(json.dumps(center, sort_keys=True))
    assert payload["counts"]["total"] == 2
    assert payload["failed"][0]["phase"] == PHASE_INSTALL_FAILED


def test_build_task_center_does_not_mutate_input() -> None:
    """聚合过程只读，不修改调用方传入的任务列表。"""
    tasks = [
        _task("m1", status="downloading"),
        _task("m2", status="complete", install_status="installing"),
    ]
    snapshot = copy.deepcopy(tasks)
    build_task_center(tasks, now=0, recent_limit=5)
    assert tasks == snapshot
