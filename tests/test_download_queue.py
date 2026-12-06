"""下载队列 / 调度 / 源选择（下载引擎 2.0 纯后端模块）测试。

覆盖：
- 任务字段 / 旧字段别名兼容；
- JSON 持久化、0600/0700 权限、原子写失败不破坏旧文件；
- 崩溃恢复（running→queued）、坏文件备份回退、历史裁剪；
- 并发上限、next_ready 顺序 / claim、暂停继续、重排、删除；
- 指数退避重试与最大重试次数；
- (game_id, provider) 去重；
- 队列最大长度 / complete 历史上限；
- 单任务速度上限字段；
- 源选择（优先级 / 探测速度 / 失败次数）与测速结果模型；
- 多线程入队。

全部使用 tmp_path 下的本地文件；测速通过注入的假 probe 完成，不联网、不操作 aria2。
"""

from __future__ import annotations

import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor

import pytest

import download_queue
from download_queue import (
    ALL_STATUSES,
    DEFAULT_CONCURRENCY,
    DEFAULT_MAX_RETRIES,
    MAX_CONCURRENCY,
    MAX_RETRIES_LIMIT,
    RETRY_BASE_DELAY,
    RETRY_MAX_DELAY,
    STATUS_COMPLETE,
    STATUS_ERROR,
    STATUS_PAUSED,
    STATUS_QUEUED,
    STATUS_RUNNING,
    ConcurrencyLimitError,
    DownloadQueue,
    QueueFullError,
    SourceCandidate,
    SpeedTestResult,
    default_state_path,
    rank_sources,
    retry_backoff_delay,
    select_source,
)

REQUIRED_TASK_FIELDS = {
    "id",
    "game_id",
    "title",
    "provider",
    "source_url",
    "size",
    "priority",
    "status",
    "created_at",
    "updated_at",
    "attempts",
    "max_retries",
    "error",
    "order",
}


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _queue_path(tmp_path) -> str:
    return str(tmp_path / "state" / "download_queue.json")


def _new_queue(tmp_path, **kwargs) -> DownloadQueue:
    return DownloadQueue(_queue_path(tmp_path), **kwargs)


def _enqueue(queue: DownloadQueue, game_id: str, provider: str = "tianyi", **overrides) -> dict:
    payload = {
        "game_id": game_id,
        "title": f"游戏 {game_id}",
        "provider": provider,
        "source_url": f"https://example.invalid/{game_id}.bin",
    }
    payload.update(overrides)
    return queue.enqueue(**payload)


def _write_state(path, tasks, *, version=1) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps({"version": version, "tasks": tasks}, ensure_ascii=False),
        encoding="utf-8",
    )


def _raw_task(task_id: str = "t1", game_id: str = "g1", **overrides) -> dict:
    task = {
        "id": task_id,
        "game_id": game_id,
        "title": f"游戏 {game_id}",
        "provider": "tianyi",
        "source_url": f"https://example.invalid/{game_id}.bin",
        "size": 0,
        "priority": 0,
        "status": STATUS_QUEUED,
        "created_at": 1000,
        "updated_at": 1000,
        "attempts": 0,
        "max_retries": DEFAULT_MAX_RETRIES,
        "error": "",
        "order": 0,
        "gid": "",
        "speed_limit": 0,
        "next_retry_at": 0,
    }
    task.update(overrides)
    return task


# ---------------------------------------------------------------------------
# 入队 / 字段归一化 / 查询
# ---------------------------------------------------------------------------


def test_enqueue_returns_required_fields_and_defaults(tmp_path):
    queue = _new_queue(tmp_path)
    task = queue.enqueue(
        game_id="g1",
        title="游戏一",
        provider="tianyi",
        source_url="https://example.invalid/g1.bin",
        size=1024,
        priority=3,
        max_retries=2,
        speed_limit=2048,
    )

    assert REQUIRED_TASK_FIELDS.issubset(task)
    assert task["id"]
    assert task["game_id"] == "g1"
    assert task["title"] == "游戏一"
    assert task["provider"] == "tianyi"
    assert task["source_url"] == "https://example.invalid/g1.bin"
    assert task["size"] == 1024
    assert task["priority"] == 3
    assert task["status"] == STATUS_QUEUED
    assert task["attempts"] == 0
    assert task["max_retries"] == 2
    assert task["error"] == ""
    assert task["order"] == 0
    assert task["speed_limit"] == 2048
    assert task["created_at"] == task["updated_at"] > 0
    assert task["next_retry_at"] == 0


def test_enqueue_accepts_mapping_and_legacy_field_aliases(tmp_path):
    queue = _new_queue(tmp_path)
    task = queue.enqueue(
        {
            "task_id": "legacy-1",
            "game_id": "g-legacy",
            "game_title": "旧任务",
            "provider": "Baidu_OpenAPI",
            "share_url": "https://example.invalid/share",
            "file_size": "2048",
            "download_speed_limit": "1048576",
            "gid": "abc123",
            "priority": "7",
            "max_retries": "99",
        }
    )

    assert task["id"] == "legacy-1"
    assert task["game_id"] == "g-legacy"
    assert task["title"] == "旧任务"
    assert task["provider"] == "baidu_openapi"
    assert task["source_url"] == "https://example.invalid/share"
    assert task["size"] == 2048
    assert task["speed_limit"] == 1048576
    assert task["gid"] == "abc123"
    assert task["priority"] == 7
    # max_retries 收敛到允许上限，避免坏输入导致无限重试。
    assert task["max_retries"] == MAX_RETRIES_LIMIT
    assert task["status"] == STATUS_QUEUED


def test_enqueue_normalizes_negative_and_invalid_numbers(tmp_path):
    queue = _new_queue(tmp_path)
    task = queue.enqueue(
        {
            "game_id": "g1",
            "title": "G1",
            "size": -5,
            "speed_limit": -1,
            "priority": "not-a-number",
            "max_retries": -3,
        }
    )
    assert task["size"] == 0
    assert task["speed_limit"] == 0
    assert task["priority"] == 0
    assert task["max_retries"] == 0


def test_enqueue_missing_title_falls_back_to_game_id(tmp_path):
    queue = _new_queue(tmp_path)
    task = queue.enqueue(game_id="only-id", provider="tianyi")
    assert task["title"] == "only-id"
    assert task["source_url"] == ""


def test_enqueue_rejects_empty_game_id(tmp_path):
    queue = _new_queue(tmp_path)
    with pytest.raises(ValueError):
        queue.enqueue(game_id="")
    with pytest.raises(ValueError):
        queue.enqueue(game_id="   ")


def test_enqueue_rejects_non_mapping_payload(tmp_path):
    queue = _new_queue(tmp_path)
    with pytest.raises(TypeError):
        queue.enqueue("g1")  # type: ignore[arg-type]


def test_enqueue_duplicate_custom_id_raises(tmp_path):
    queue = _new_queue(tmp_path)
    queue.enqueue(game_id="g1", title="G1", id="task-x")
    with pytest.raises(ValueError):
        queue.enqueue(game_id="g2", title="G2", id="task-x")


def test_get_and_list_return_copies(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1")
    _enqueue(queue, "g2")

    view = queue.get(first["id"])
    assert view is not None and view["game_id"] == "g1"
    view["title"] = "被外部改掉"
    assert queue.get(first["id"])["title"] == "游戏 g1"

    listed = queue.list()
    assert [task["game_id"] for task in listed] == ["g1", "g2"]
    listed[0]["status"] = STATUS_ERROR
    assert queue.get(first["id"])["status"] == STATUS_QUEUED
    assert queue.get("missing-id") is None
    assert queue.get("") is None


def test_list_filters_by_status_and_provider(tmp_path):
    queue = _new_queue(tmp_path)
    t1 = _enqueue(queue, "g1", provider="tianyi")
    t2 = _enqueue(queue, "g2", provider="baidu_openapi")
    t3 = _enqueue(queue, "g3", provider="tianyi")
    queue.mark_running(t1["id"])
    queue.mark_complete(t2["id"])

    assert [t["id"] for t in queue.list(status=STATUS_QUEUED)] == [t3["id"]]
    assert [t["id"] for t in queue.list(status=[STATUS_RUNNING, STATUS_COMPLETE])] == [
        t1["id"],
        t2["id"],
    ]
    assert [t["id"] for t in queue.list(provider="tianyi")] == [t1["id"], t3["id"]]
    assert [t["id"] for t in queue.list(include_complete=False)] == [t1["id"], t3["id"]]
    with pytest.raises(ValueError):
        queue.list(status="not-a-status")


# ---------------------------------------------------------------------------
# 持久化 / 原子写 / 权限
# ---------------------------------------------------------------------------


def test_state_file_private_valid_json_and_no_temp_files(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")

    path = tmp_path / "state" / "download_queue.json"
    assert path.is_file()
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["version"] == 1
    assert len(raw["tasks"]) == 1
    assert raw["tasks"][0]["id"] == task["id"]

    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(path.parent).st_mode) == 0o700
    assert list(path.parent.glob(".download_queue_*")) == []


def test_reload_restores_tasks_and_order(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1")
    second = _enqueue(queue, "g2")
    queue.reorder([second["id"], first["id"]])

    reloaded = _new_queue(tmp_path)
    tasks = reloaded.list()
    assert [task["id"] for task in tasks] == [second["id"], first["id"]]
    assert [task["order"] for task in tasks] == [0, 1]
    assert [task["game_id"] for task in tasks] == ["g2", "g1"]


def test_serialize_failure_keeps_previous_state(tmp_path, monkeypatch):
    queue = _new_queue(tmp_path)
    _enqueue(queue, "g1")
    path = tmp_path / "state" / "download_queue.json"
    before = path.read_text(encoding="utf-8")

    def boom(payload):
        raise RuntimeError("disk full")

    monkeypatch.setattr(download_queue, "_serialize_state", boom)
    with pytest.raises(RuntimeError):
        _enqueue(queue, "g2")

    assert [task["game_id"] for task in queue.list()] == ["g1"]
    assert path.read_text(encoding="utf-8") == before
    assert list(path.parent.glob(".download_queue_*")) == []
    assert [task["game_id"] for task in _new_queue(tmp_path).list()] == ["g1"]


def test_replace_failure_keeps_previous_state(tmp_path, monkeypatch):
    queue = _new_queue(tmp_path)
    _enqueue(queue, "g1")
    path = tmp_path / "state" / "download_queue.json"
    before = path.read_text(encoding="utf-8")

    real_replace = download_queue.os.replace

    def boom(src, dst):
        raise OSError("rename failed")

    monkeypatch.setattr(download_queue.os, "replace", boom)
    try:
        with pytest.raises(OSError):
            _enqueue(queue, "g2")
    finally:
        monkeypatch.setattr(download_queue.os, "replace", real_replace)

    assert [task["game_id"] for task in queue.list()] == ["g1"]
    assert path.read_text(encoding="utf-8") == before
    assert list(path.parent.glob(".download_queue_*")) == []
    assert [task["game_id"] for task in _new_queue(tmp_path).list()] == ["g1"]


def test_crashed_temp_file_is_cleaned_on_load(tmp_path):
    queue = _new_queue(tmp_path)
    _enqueue(queue, "g1")
    state_dir = tmp_path / "state"
    stale = state_dir / ".download_queue_deadbeef.json"
    stale.write_text("{truncated", encoding="utf-8")

    reloaded = _new_queue(tmp_path)
    assert not stale.exists()
    assert [task["game_id"] for task in reloaded.list()] == ["g1"]


def test_missing_state_file_starts_empty_and_creates_dir(tmp_path):
    queue = _new_queue(tmp_path)
    assert queue.list() == []
    assert len(queue) == 0
    _enqueue(queue, "g1")
    assert (tmp_path / "state" / "download_queue.json").is_file()


def test_state_path_cannot_be_directory(tmp_path):
    with pytest.raises(ValueError):
        DownloadQueue(str(tmp_path), auto_load=False)
    with pytest.raises(ValueError):
        DownloadQueue("")


# ---------------------------------------------------------------------------
# 损坏回退
# ---------------------------------------------------------------------------


def test_corrupt_json_is_backed_up_and_falls_back_empty(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not valid json", encoding="utf-8")

    queue = DownloadQueue(str(path))
    assert queue.list() == []
    assert queue.last_corrupt_backup
    backup = path.__class__(queue.last_corrupt_backup)
    assert backup.is_file()
    assert stat.S_IMODE(os.stat(backup).st_mode) == 0o600
    assert not path.exists()

    _enqueue(queue, "g1")
    assert path.is_file()
    assert len(json.loads(path.read_text(encoding="utf-8"))["tasks"]) == 1


def test_non_dict_top_level_is_backed_up(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(path, [])
    path.write_text("[]", encoding="utf-8")

    queue = DownloadQueue(str(path))
    assert queue.list() == []
    assert queue.last_corrupt_backup
    assert not path.exists()


def test_tasks_field_not_list_falls_back_empty_without_crash(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(path, [])
    path.write_text(json.dumps({"version": 1, "tasks": "oops"}), encoding="utf-8")

    queue = DownloadQueue(str(path))
    assert queue.list() == []
    # 只是结构非法而不是损坏，原文件保留，避免误删用户数据。
    assert path.exists()
    assert queue.last_corrupt_backup == ""


def test_bad_task_records_are_dropped_good_ones_kept(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(
        path,
        [
            _raw_task("t1", "g1"),
            "not-a-task",
            {"game_id": ""},
            {"id": "t3", "game_id": "g3", "status": "removed"},
            _raw_task("t4", "g4", status="paused"),
            None,
        ],
    )

    queue = DownloadQueue(str(path))
    tasks = queue.list()
    assert [task["id"] for task in tasks] == ["t1", "t4"]
    assert tasks[1]["status"] == STATUS_PAUSED


# ---------------------------------------------------------------------------
# 状态恢复
# ---------------------------------------------------------------------------


def test_recovery_running_becomes_queued(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1", gid="aria2-gid")
    queue.mark_running(task["id"])
    assert queue.get(task["id"])["status"] == STATUS_RUNNING

    reloaded = _new_queue(tmp_path)
    recovered = reloaded.get(task["id"])
    assert recovered["status"] == STATUS_QUEUED
    assert recovered["gid"] == "aria2-gid"
    assert recovered["attempts"] == 0
    assert reloaded.stats()["running"] == 0


def test_recovery_preserves_paused_error_complete_and_queued(tmp_path):
    queue = _new_queue(tmp_path)
    queued = _enqueue(queue, "g1")
    paused = _enqueue(queue, "g2")
    errored = _enqueue(queue, "g3")
    completed = _enqueue(queue, "g4")
    queue.pause(paused["id"])
    queue.mark_error(errored["id"], "下载失败", now=1234)
    queue.mark_complete(completed["id"], now=1235)

    reloaded = _new_queue(tmp_path)
    assert reloaded.get(queued["id"])["status"] == STATUS_QUEUED
    assert reloaded.get(paused["id"])["status"] == STATUS_PAUSED
    assert reloaded.get(errored["id"])["status"] == STATUS_ERROR
    assert reloaded.get(errored["id"])["attempts"] == 1
    assert reloaded.get(errored["id"])["error"] == "下载失败"
    assert reloaded.get(completed["id"])["status"] == STATUS_COMPLETE


def test_recovery_dedupes_unfinished_duplicates(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(
        path,
        [
            _raw_task("t1", "g1", order=0),
            _raw_task("t2", "g1", order=1),
            _raw_task("t3", "g1", provider="baidu_openapi", order=2),
            _raw_task("t4", "g1", status=STATUS_COMPLETE, order=3),
        ],
    )

    queue = DownloadQueue(str(path))
    tasks = queue.list()
    unfinished_g1 = [
        task
        for task in tasks
        if task["game_id"] == "g1"
        and task["provider"] == "tianyi"
        and task["status"] in {STATUS_QUEUED, STATUS_RUNNING, STATUS_PAUSED, STATUS_ERROR}
    ]
    assert len(unfinished_g1) == 1
    assert unfinished_g1[0]["id"] == "t1"
    assert {task["id"] for task in tasks} == {"t1", "t3", "t4"}
    # order 在加载后重新连续编号。
    assert [task["order"] for task in tasks] == [0, 1, 2]


def test_recovery_normalizes_legacy_status_and_fields(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(
        path,
        [
            {
                "task_id": "legacy-waiting",
                "game_id": "g1",
                "game_title": "旧标题",
                "share_url": "https://example.invalid/share",
                "file_size": 4096,
                "status": "waiting",
                "created_at": 10,
                "updated_at": 10,
                "order": 0,
            },
            {
                "id": "legacy-active",
                "game_id": "g2",
                "status": "active",
                "order": 1,
            },
            {"id": "legacy-removed", "game_id": "g3", "status": "removed", "order": 2},
        ],
    )

    queue = DownloadQueue(str(path))
    tasks = queue.list()
    assert [task["id"] for task in tasks] == ["legacy-waiting", "legacy-active"]
    assert tasks[0]["title"] == "旧标题"
    assert tasks[0]["source_url"] == "https://example.invalid/share"
    assert tasks[0]["size"] == 4096
    assert tasks[0]["status"] == STATUS_QUEUED
    assert tasks[1]["status"] == STATUS_QUEUED


def test_recovery_prunes_completed_history(tmp_path):
    path = tmp_path / "state" / "download_queue.json"
    _write_state(
        path,
        [
            _raw_task("c1", "g1", status=STATUS_COMPLETE, updated_at=100, order=0),
            _raw_task("c2", "g2", status=STATUS_COMPLETE, updated_at=200, order=1),
            _raw_task("c3", "g3", status=STATUS_COMPLETE, updated_at=300, order=2),
            _raw_task("c4", "g4", status=STATUS_COMPLETE, updated_at=400, order=3),
        ],
    )

    queue = DownloadQueue(str(path), max_complete_history=2)
    assert [task["id"] for task in queue.list()] == ["c3", "c4"]


# ---------------------------------------------------------------------------
# 并发限制
# ---------------------------------------------------------------------------


def test_default_concurrency_is_in_supported_range(tmp_path):
    assert 1 <= DEFAULT_CONCURRENCY <= MAX_CONCURRENCY
    queue = _new_queue(tmp_path)
    assert queue.max_concurrency == DEFAULT_CONCURRENCY

    assert DownloadQueue(_queue_path(tmp_path), max_concurrency=0, auto_load=True).max_concurrency == 1
    assert DownloadQueue(_queue_path(tmp_path), max_concurrency=99, auto_load=True).max_concurrency == MAX_CONCURRENCY
    assert queue.set_max_concurrency(1) == 1
    assert queue.set_max_concurrency(3) == 3
    assert queue.set_max_concurrency(100) == MAX_CONCURRENCY


def test_next_ready_respects_concurrency_limit_and_frees_slot(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=2)
    t1 = _enqueue(queue, "g1")
    t2 = _enqueue(queue, "g2")
    t3 = _enqueue(queue, "g3")

    assert queue.next_ready()["id"] == t1["id"]
    queue.mark_running(t1["id"])
    assert queue.next_ready()["id"] == t2["id"]
    queue.mark_running(t2["id"])
    assert queue.next_ready() is None
    assert queue.stats(now=10**9)["running"] == 2
    assert queue.stats(now=10**9)["available_slots"] == 0

    queue.mark_complete(t1["id"])
    assert queue.next_ready()["id"] == t3["id"]


def test_mark_running_over_limit_raises_and_keeps_status(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=1)
    t1 = _enqueue(queue, "g1")
    t2 = _enqueue(queue, "g2")
    queue.mark_running(t1["id"])

    with pytest.raises(ConcurrencyLimitError) as excinfo:
        queue.mark_running(t2["id"])
    assert excinfo.value.running == 1
    assert excinfo.value.limit == 1
    assert queue.get(t2["id"])["status"] == STATUS_QUEUED


def test_next_ready_claim_marks_running_in_same_step(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=1)
    t1 = _enqueue(queue, "g1")
    t2 = _enqueue(queue, "g2")

    claimed = queue.next_ready(claim=True)
    assert claimed["id"] == t1["id"]
    assert claimed["status"] == STATUS_RUNNING
    assert queue.get(t1["id"])["status"] == STATUS_RUNNING
    assert queue.next_ready() is None

    reloaded = _new_queue(tmp_path)
    assert reloaded.get(t1["id"])["status"] == STATUS_QUEUED
    assert reloaded.get(t2["id"])["status"] == STATUS_QUEUED


def test_next_ready_batch_claims_up_to_available_slots(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=2)
    tasks = [_enqueue(queue, f"g{index}") for index in range(4)]

    batch = queue.next_ready_batch(claim=True)
    assert [task["id"] for task in batch] == [tasks[0]["id"], tasks[1]["id"]]
    assert all(task["status"] == STATUS_RUNNING for task in batch)
    assert queue.next_ready_batch(claim=True) == []

    queue.mark_complete(tasks[0]["id"])
    rest = queue.next_ready_batch(limit=5, claim=True)
    assert len(rest) == 1
    assert rest[0]["status"] == STATUS_RUNNING


def test_next_ready_batch_without_claim_does_not_mutate(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=3)
    _enqueue(queue, "g1")
    _enqueue(queue, "g2")
    _enqueue(queue, "g3")

    batch = queue.next_ready_batch(limit=2)
    assert len(batch) == 2
    assert all(task["status"] == STATUS_QUEUED for task in queue.list())
    assert queue.next_ready_batch(limit=0) == []


# ---------------------------------------------------------------------------
# 暂停 / 继续 / 删除 / 重排
# ---------------------------------------------------------------------------


def test_pause_running_frees_concurrency_slot_and_resume_requeues(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=1)
    t1 = _enqueue(queue, "g1")
    t2 = _enqueue(queue, "g2")
    queue.mark_running(t1["id"])

    paused = queue.pause(t1["id"], now=100)
    assert paused["status"] == STATUS_PAUSED
    assert paused["updated_at"] == 100
    assert queue.next_ready()["id"] == t2["id"]

    resumed = queue.resume(t1["id"], now=101)
    assert resumed["status"] == STATUS_QUEUED
    assert resumed["next_retry_at"] == 0

    reloaded = _new_queue(tmp_path)
    assert reloaded.get(t1["id"])["status"] == STATUS_QUEUED


def test_pause_resume_idempotent_and_invalid_transitions(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    completed = _enqueue(queue, "g2")
    queue.mark_complete(completed["id"])

    assert queue.pause(task["id"])["status"] == STATUS_PAUSED
    assert queue.pause(task["id"])["status"] == STATUS_PAUSED
    assert queue.resume(task["id"])["status"] == STATUS_QUEUED
    assert queue.resume(task["id"])["status"] == STATUS_QUEUED

    assert queue.pause(completed["id"]) is None
    assert queue.resume(completed["id"]) is None
    assert queue.pause("missing") is None
    assert queue.resume("missing") is None


def test_remove_frees_slot_and_persists(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=1)
    t1 = _enqueue(queue, "g1")
    t2 = _enqueue(queue, "g2")
    queue.mark_running(t1["id"])

    assert queue.remove(t1["id"]) is True
    assert queue.remove(t1["id"]) is False
    assert queue.next_ready()["id"] == t2["id"]
    reloaded = _new_queue(tmp_path)
    assert reloaded.get(t1["id"]) is None
    assert reloaded.get(t2["id"]) is not None


def test_reorder_full_and_partial(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1")
    second = _enqueue(queue, "g2")
    third = _enqueue(queue, "g3")

    ordered = queue.reorder([third["id"], first["id"], second["id"]])
    assert [task["game_id"] for task in ordered] == ["g3", "g1", "g2"]
    assert [task["order"] for task in ordered] == [0, 1, 2]
    assert queue.next_ready()["game_id"] == "g3"

    partial = queue.reorder([second["id"]])
    assert [task["game_id"] for task in partial] == ["g2", "g3", "g1"]
    assert [task["order"] for task in partial] == [0, 1, 2]


def test_reorder_persists_and_rejects_bad_input(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1")
    second = _enqueue(queue, "g2")
    queue.reorder([second["id"], first["id"]])

    reloaded = _new_queue(tmp_path)
    assert [task["game_id"] for task in reloaded.list()] == ["g2", "g1"]

    with pytest.raises(ValueError):
        queue.reorder(["missing"])
    with pytest.raises(ValueError):
        queue.reorder([first["id"], first["id"]])
    with pytest.raises(TypeError):
        queue.reorder(first["id"])  # type: ignore[arg-type]
    assert [task["game_id"] for task in queue.reorder([])] == ["g2", "g1"]


# ---------------------------------------------------------------------------
# 重试 / 退避
# ---------------------------------------------------------------------------


def test_retry_backoff_delay_is_exponential_with_cap():
    assert retry_backoff_delay(0) == 0
    assert retry_backoff_delay(-1) == 0
    assert retry_backoff_delay(1) == RETRY_BASE_DELAY
    assert retry_backoff_delay(2) == RETRY_BASE_DELAY * 2
    assert retry_backoff_delay(3) == RETRY_BASE_DELAY * 4
    assert retry_backoff_delay(50) == RETRY_MAX_DELAY
    assert retry_backoff_delay(3, base=1, cap=3) == 3


def test_mark_error_records_attempt_and_error(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    queue.mark_running(task["id"])

    errored = queue.mark_error(task["id"], "网络超时", now=500)
    assert errored["status"] == STATUS_ERROR
    assert errored["attempts"] == 1
    assert errored["error"] == "网络超时"
    assert errored["updated_at"] == 500
    assert errored["next_retry_at"] == 0

    errored = queue.mark_error(task["id"], "再次失败", now=501)
    assert errored["attempts"] == 2
    assert queue.get(task["id"])["attempts"] == 2

    reloaded = _new_queue(tmp_path)
    assert reloaded.get(task["id"])["attempts"] == 2


def test_retry_schedules_exponential_backoff_and_next_ready_waits(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=1)
    task = _enqueue(queue, "g1", max_retries=3)
    queue.mark_error(task["id"], "失败", now=1000)

    retried = queue.retry(task["id"], now=1000)
    assert retried["status"] == STATUS_QUEUED
    assert retried["attempts"] == 1
    assert retried["next_retry_at"] == 1000 + RETRY_BASE_DELAY

    assert queue.next_ready(now=1000 + RETRY_BASE_DELAY - 1) is None
    assert queue.next_ready(now=1000 + RETRY_BASE_DELAY)["id"] == task["id"]
    queue.mark_running(task["id"], now=1002)

    # 第二次失败 → 退避时间翻倍（attempts=2）。
    queue.mark_error(task["id"], "失败2", now=3000)
    retried = queue.retry(task["id"], now=3000)
    assert retried["next_retry_at"] == 3000 + RETRY_BASE_DELAY * 2
    assert queue.next_ready(now=3000 + RETRY_BASE_DELAY) is None
    assert queue.next_ready(now=3000 + RETRY_BASE_DELAY * 2)["id"] == task["id"]


def test_retry_stops_at_max_retries(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1", max_retries=2)

    queue.mark_error(task["id"], "失败1", now=10)
    assert queue.can_retry(task["id"]) is True
    assert queue.retry(task["id"], now=10)["status"] == STATUS_QUEUED

    queue.mark_error(task["id"], "失败2", now=20)
    assert queue.get(task["id"])["attempts"] == 2
    assert queue.can_retry(task["id"]) is False
    assert queue.retry(task["id"], now=20) is None
    assert queue.get(task["id"])["status"] == STATUS_ERROR
    assert queue.next_ready(now=10**9) is None

    reloaded = _new_queue(tmp_path)
    assert reloaded.can_retry(task["id"]) is False
    assert reloaded.retry(task["id"], now=30) is None


def test_retry_rejects_non_error_and_missing(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    assert queue.retry(task["id"]) is None
    assert queue.retry("missing") is None
    queue.pause(task["id"])
    assert queue.retry(task["id"]) is None


def test_mark_complete_clears_error_and_allows_reenqueue(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    queue.mark_error(task["id"], "失败", now=10)

    completed = queue.mark_complete(task["id"], now=20)
    assert completed["status"] == STATUS_COMPLETE
    assert completed["error"] == ""
    assert completed["next_retry_at"] == 0

    # complete 是历史记录，不参与去重，允许重新下载。
    refreshed = _enqueue(queue, "g1")
    assert refreshed["id"] != task["id"]
    assert "deduplicated" not in refreshed
    assert len(queue.list()) == 2


def test_mark_error_on_complete_is_ignored(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    queue.mark_complete(task["id"])
    assert queue.mark_error(task["id"], "不该发生") is None
    assert queue.get(task["id"])["status"] == STATUS_COMPLETE


# ---------------------------------------------------------------------------
# 去重
# ---------------------------------------------------------------------------


def test_duplicate_unfinished_task_is_deduplicated(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1", title="第一次")
    duplicate = _enqueue(queue, "g1", title="第二次")

    assert duplicate["id"] == first["id"]
    assert duplicate["deduplicated"] is True
    assert queue.get(first["id"])["title"] == "第一次"
    assert len(queue.list()) == 1
    # deduplicated 是返回视图的瞬态标记，不落盘。
    raw = json.loads((tmp_path / "state" / "download_queue.json").read_text(encoding="utf-8"))
    assert "deduplicated" not in raw["tasks"][0]


def test_dedupe_is_scoped_by_provider(tmp_path):
    queue = _new_queue(tmp_path)
    tianyi = _enqueue(queue, "g1", provider="tianyi")
    baidu = _enqueue(queue, "g1", provider="baidu_openapi")
    assert tianyi["id"] != baidu["id"]
    assert len(queue.list()) == 2


def test_dedupe_considers_paused_and_error_tasks(tmp_path):
    queue = _new_queue(tmp_path)
    paused = _enqueue(queue, "g1")
    queue.pause(paused["id"])
    assert _enqueue(queue, "g1")["deduplicated"] is True

    errored = _enqueue(queue, "g2")
    queue.mark_error(errored["id"], "失败")
    assert _enqueue(queue, "g2")["deduplicated"] is True


def test_removed_task_can_be_enqueued_again(tmp_path):
    queue = _new_queue(tmp_path)
    first = _enqueue(queue, "g1")
    assert queue.remove(first["id"]) is True
    second = _enqueue(queue, "g1")
    assert second["id"] != first["id"]
    assert "deduplicated" not in second


# ---------------------------------------------------------------------------
# 队列长度 / 历史上限
# ---------------------------------------------------------------------------


def test_queue_full_raises_and_complete_frees_slot(tmp_path):
    queue = _new_queue(tmp_path, max_queue_size=2)
    first = _enqueue(queue, "g1")
    _enqueue(queue, "g2")

    with pytest.raises(QueueFullError) as excinfo:
        _enqueue(queue, "g3")
    assert excinfo.value.size == 2
    assert excinfo.value.limit == 2

    queue.mark_complete(first["id"])
    _enqueue(queue, "g3")
    assert queue.stats()["unfinished"] == 2
    assert len(queue.list()) == 3
    assert len(queue.list(include_complete=False)) == 2


def test_queue_full_duplicate_is_deduplicated_instead_of_raising(tmp_path):
    queue = _new_queue(tmp_path, max_queue_size=2)
    _enqueue(queue, "g1")
    _enqueue(queue, "g2")

    duplicate = _enqueue(queue, "g1")
    assert duplicate["deduplicated"] is True
    assert queue.stats()["unfinished"] == 2


def test_complete_history_is_pruned_on_mark_complete(tmp_path):
    queue = _new_queue(tmp_path, max_complete_history=2)
    tasks = [_enqueue(queue, f"g{index}") for index in range(3)]

    queue.mark_complete(tasks[0]["id"], now=100)
    queue.mark_complete(tasks[1]["id"], now=200)
    queue.mark_complete(tasks[2]["id"], now=300)

    completed_ids = [task["id"] for task in queue.list(status=STATUS_COMPLETE)]
    assert completed_ids == [tasks[1]["id"], tasks[2]["id"]]
    assert len(queue.list()) == 2
    reloaded = _new_queue(tmp_path, max_complete_history=2)
    assert [task["id"] for task in reloaded.list()] == [tasks[1]["id"], tasks[2]["id"]]


def test_complete_history_prunes_oldest_completion(tmp_path):
    queue = _new_queue(tmp_path, max_complete_history=2)
    first = _enqueue(queue, "g1")
    second = _enqueue(queue, "g2")
    third = _enqueue(queue, "g3")

    # 完成时间与入队 order 相反：最晚入队的 third 最先完成。
    queue.mark_complete(third["id"], now=100)
    queue.mark_complete(second["id"], now=200)
    queue.mark_complete(first["id"], now=300)

    completed_ids = [task["id"] for task in queue.list(status=STATUS_COMPLETE)]
    assert completed_ids == [first["id"], second["id"]]
    assert queue.get(third["id"]) is None


def test_speed_test_result_rejects_string_false_ok():
    result = SpeedTestResult.from_dict({"ok": "false", "speed": 9999})
    assert result.ok is False
    ranked = rank_sources(
        [SourceCandidate(provider="a", url="https://a")],
        lambda _candidate: {"ok": "false", "speed": 9999},
    )
    assert ranked[0].speed == 0


# ---------------------------------------------------------------------------
# 速度上限 / gid / 统计
# ---------------------------------------------------------------------------


def test_speed_limit_field_and_setter(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1", speed_limit=1024)
    assert task["speed_limit"] == 1024

    updated = queue.set_speed_limit(task["id"], 2048, now=50)
    assert updated["speed_limit"] == 2048
    assert updated["updated_at"] == 50
    assert queue.set_speed_limit(task["id"], -9)["speed_limit"] == 0
    assert queue.set_speed_limit("missing", 100) is None

    reloaded = _new_queue(tmp_path)
    assert reloaded.get(task["id"])["speed_limit"] == 0


def test_set_gid_is_recorded_and_persisted(tmp_path):
    queue = _new_queue(tmp_path)
    task = _enqueue(queue, "g1")
    updated = queue.set_gid(task["id"], "gid-123", now=70)
    assert updated["gid"] == "gid-123"
    assert updated["updated_at"] == 70
    assert queue.set_gid("missing", "x") is None
    reloaded = _new_queue(tmp_path)
    assert reloaded.get(task["id"])["gid"] == "gid-123"


def test_stats_summary(tmp_path):
    queue = _new_queue(tmp_path, max_concurrency=2)
    queued = _enqueue(queue, "g1")
    _enqueue(queue, "g2")
    completed = _enqueue(queue, "g3")
    queue.mark_running(queued["id"])
    queue.mark_complete(completed["id"])

    stats = queue.stats(now=10**9)
    assert stats["total"] == 3
    assert stats["unfinished"] == 2
    assert stats["running"] == 1
    assert stats["available_slots"] == 1
    assert stats["ready"] == 1
    assert stats["by_status"] == {
        STATUS_QUEUED: 1,
        STATUS_RUNNING: 1,
        STATUS_PAUSED: 0,
        STATUS_COMPLETE: 1,
        STATUS_ERROR: 0,
    }
    assert set(stats["by_status"]) == set(ALL_STATUSES)
    assert stats["max_concurrency"] == 2
    assert stats["state_path"] == _queue_path(tmp_path)


# ---------------------------------------------------------------------------
# 多线程安全
# ---------------------------------------------------------------------------


def test_concurrent_enqueues_are_consistent(tmp_path):
    queue = _new_queue(tmp_path, max_queue_size=500)

    def add(index: int) -> dict:
        return _enqueue(queue, f"g{index}", provider="tianyi")

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(add, range(40)))

    assert len(queue) == 40
    assert len({task["id"] for task in results}) == 40
    assert {task["game_id"] for task in queue.list()} == {f"g{i}" for i in range(40)}
    raw = json.loads((tmp_path / "state" / "download_queue.json").read_text(encoding="utf-8"))
    assert len(raw["tasks"]) == 40
    assert len(_new_queue(tmp_path)) == 40


def test_concurrent_marks_complete_are_serialized(tmp_path):
    queue = _new_queue(tmp_path)
    tasks = [_enqueue(queue, f"g{index}") for index in range(10)]

    def complete(task_id: str) -> bool:
        return queue.mark_complete(task_id) is not None

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(complete, [task["id"] for task in tasks]))

    assert all(results)
    assert queue.stats()["by_status"][STATUS_COMPLETE] == 10


# ---------------------------------------------------------------------------
# 源选择 / 测速结果模型
# ---------------------------------------------------------------------------


def test_select_source_prefers_priority():
    candidates = [
        SourceCandidate(provider="tianyi", url="https://a", priority=0),
        SourceCandidate(provider="baidu_openapi", url="https://b", priority=5),
        SourceCandidate(provider="tianyi", url="https://c", priority=1),
    ]
    best = select_source(candidates)
    assert best is not None
    assert best.url == "https://b"
    assert best.priority == 5


def test_select_source_uses_injected_probe_speed():
    candidates = [
        SourceCandidate(provider="tianyi", url="https://slow"),
        SourceCandidate(provider="baidu_openapi", url="https://fast"),
    ]
    probed = []

    def probe(candidate):
        probed.append(candidate.url)
        return {"https://slow": 1000, "https://fast": 9000}[candidate.url]

    best = select_source(candidates, probe)
    assert best is not None
    assert best.url == "https://fast"
    assert best.speed == 9000
    assert sorted(probed) == ["https://fast", "https://slow"]


def test_select_source_uses_candidate_speed_when_no_probe():
    candidates = [
        SourceCandidate(provider="tianyi", url="https://slow", speed=100),
        SourceCandidate(provider="baidu_openapi", url="https://fast", speed=5000),
    ]
    assert select_source(candidates).url == "https://fast"


def test_select_source_tiebreaks_by_failures_then_input_order():
    candidates = [
        SourceCandidate(provider="a", url="https://flaky", failed_attempts=3),
        SourceCandidate(provider="b", url="https://stable", failed_attempts=1),
        SourceCandidate(provider="c", url="https://stable-later", failed_attempts=1),
    ]
    ranked = rank_sources(candidates)
    assert [candidate.url for candidate in ranked] == [
        "https://stable",
        "https://stable-later",
        "https://flaky",
    ]


def test_select_source_survives_probe_errors():
    candidates = [
        SourceCandidate(provider="a", url="https://broken"),
        SourceCandidate(provider="b", url="https://works"),
    ]

    def probe(candidate):
        if candidate.url == "https://broken":
            raise RuntimeError("probe exploded")
        return SpeedTestResult(provider="b", url=candidate.url, speed=4096, ok=True)

    best = select_source(candidates, probe)
    assert best is not None
    assert best.url == "https://works"
    assert best.speed == 4096


def test_select_source_empty_and_invalid_candidates_return_none():
    assert select_source([]) is None
    assert select_source(None) is None
    assert select_source([None, "bad", 42]) is None
    assert select_source([SourceCandidate(provider="a", url="")]) is None
    assert select_source([{"provider": "a"}]) is None


def test_select_source_accepts_mapping_candidates_with_aliases():
    best = select_source(
        [
            {"provider": "tianyi", "down_url": "https://legacy", "failures": 2, "priority": 1},
            {"provider": "tianyi", "url": "https://plain", "priority": 0},
        ]
    )
    assert isinstance(best, SourceCandidate)
    assert best.url == "https://legacy"
    assert best.failed_attempts == 2
    assert best.priority == 1


def test_select_source_provider_filter():
    candidates = [
        SourceCandidate(provider="tianyi", url="https://a", priority=9),
        SourceCandidate(provider="baidu_openapi", url="https://b", priority=0),
    ]
    best = select_source(candidates, provider="baidu_openapi")
    assert best is not None
    assert best.url == "https://b"


@pytest.mark.parametrize(
    "probe_result",
    [
        1234,
        1234.9,
        {"speed": 1234},
        {"speed": 1234, "ok": True},
        SpeedTestResult(provider="a", url="https://a", speed=1234, ok=True),
    ],
)
def test_probe_result_shapes_are_accepted(probe_result):
    ranked = rank_sources([SourceCandidate(provider="a", url="https://a")], lambda _c: probe_result)
    assert len(ranked) == 1
    assert ranked[0].speed == 1234


@pytest.mark.parametrize(
    "probe_result",
    [
        None,
        {"speed": 9999, "ok": False},
        SpeedTestResult(provider="a", url="https://a", speed=9999, ok=False),
    ],
)
def test_probe_failure_results_count_as_zero_speed(probe_result):
    ranked = rank_sources([SourceCandidate(provider="a", url="https://a")], lambda _c: probe_result)
    assert ranked[0].speed == 0


def test_rank_sources_orders_by_priority_speed_and_failures():
    candidates = [
        {"url": "https://p0-fast", "priority": 0, "speed": 9000, "failures": 0},
        {"url": "https://p5-slow", "priority": 5, "speed": 10, "failures": 0},
        {"url": "https://p0-slow", "priority": 0, "speed": 100, "failures": 0},
        {"url": "https://p0-fast-flaky", "priority": 0, "speed": 9000, "failures": 2},
    ]
    ranked = rank_sources(candidates)
    assert [candidate.url for candidate in ranked] == [
        "https://p5-slow",
        "https://p0-fast",
        "https://p0-fast-flaky",
        "https://p0-slow",
    ]


def test_speed_test_result_model_roundtrip():
    result = SpeedTestResult(
        provider="Tianyi",
        url=" https://example.invalid/source ",
        speed=-100,
        ok=True,
        latency_ms=-5,
        sample_bytes=-1,
        duration_ms=50,
        error="  ",
        tested_at=-3,
    )
    assert result.provider == "tianyi"
    assert result.url == "https://example.invalid/source"
    assert result.speed == 0
    assert result.latency_ms == 0
    assert result.sample_bytes == 0
    assert result.duration_ms == 50
    assert result.tested_at == 0
    assert result.speed_mbps == 0.0

    restored = SpeedTestResult.from_dict(
        {
            "provider": "baidu_openapi",
            "source_url": "https://b",
            "speed": 1024 * 1024,
            "ok": True,
            "tested_at": 99,
        }
    )
    assert restored.url == "https://b"
    assert restored.speed_mbps == 1.0
    assert restored.tested_at == 99
    assert json.loads(json.dumps(restored.to_dict()))["speed"] == 1024 * 1024


def test_source_candidate_from_dict_defaults():
    candidate = SourceCandidate.from_dict({"url": "https://x"})
    assert candidate.url == "https://x"
    assert candidate.provider == ""
    assert candidate.priority == 0
    assert candidate.speed == 0
    assert candidate.failed_attempts == 0
    with pytest.raises(TypeError):
        SourceCandidate.from_dict("not-a-mapping")


def test_speed_test_probe_protocol_is_interface_only():
    def offline_probe(candidate):
        return {"speed": 0, "ok": False}

    assert isinstance(offline_probe, download_queue.SpeedTestProbe)
    assert not isinstance("not-a-probe", download_queue.SpeedTestProbe)
    # 只定义接口：模块不应该替调用方发起网络测速。
    assert not hasattr(download_queue, "speed_test")


def test_default_state_path_helper(tmp_path):
    base = str(tmp_path / "data")
    path = default_state_path(base)
    assert path == os.path.join(os.path.abspath(base), "download_queue.json")
    assert default_state_path(str(tmp_path / "other")).endswith("download_queue.json")
