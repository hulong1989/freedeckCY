"""云存档版本中心 Save Vault 单元测试。

覆盖：
- 存储：原子写 / 权限 0700+0600 / 损坏与非法结构回退 / 临时文件清理；
- add_snapshot / list_snapshots / get_snapshot 的元数据、哈希派生、排序、上限；
- prune 保留策略（最近 N + 每日一份 + 年龄窗口）；
- delete_snapshot；
- build_restore_plan 的路径校验 / 冲突 / 覆盖 / 备份建议 / 符号链接逃逸；
- 并发读写基本正确性。

全部使用 tmp_path，不联网、不触碰真实 Decky / Steam / 用户目录。
"""

from __future__ import annotations

import hashlib
import json
import os
import stat
import threading
import time

import pytest

import save_vault as sv

DAY = 86400


# ---------------------------------------------------------------------------
# 公共辅助
# ---------------------------------------------------------------------------


def _root(tmp_path, name="vault"):
    """返回一个尚未创建的索引根目录路径（由被测模块负责创建 0700）。"""
    return tmp_path / name


def _base_ts(year=2026, month=3, day=15, hour=12):
    """构造本地时区的固定时间戳，避免「日」边界受运行时刻/时区影响。"""
    return int(time.mktime((year, month, day, hour, 0, 0, 0, 0, -1)))


def _write(root, rel_path, content=b"save-data"):
    path = root / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    return path


def _raw_store(root):
    return json.loads((root / "save_vault.json").read_text(encoding="utf-8"))


def _write_raw_store(root, store):
    root.mkdir(parents=True, exist_ok=True)
    (root / "save_vault.json").write_text(json.dumps(store), encoding="utf-8")


def _manual_snapshot(snapshot_id="tampered", files=(), created_at=1760000000):
    return {
        "id": snapshot_id,
        "created_at": created_at,
        "reason": "manual",
        "source": "local",
        "size_bytes": sum(1 for _ in files),
        "files": [{"path": path, "size_bytes": 1, "sha256": ""} for path in files],
    }


def _add(root, game_id="game-1", files=None, **kwargs):
    return sv.add_snapshot(
        root,
        game_id,
        files if files is not None else [{"path": "saves/slot1.dat", "size_bytes": 10}],
        **kwargs,
    )


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


# ---------------------------------------------------------------------------
# 存储：原子 / 权限 / 损坏回退
# ---------------------------------------------------------------------------


def test_store_created_with_private_permissions(tmp_path):
    root = _root(tmp_path)
    assert not root.exists()

    sv.add_snapshot(root, "game-1", [{"path": "saves/slot1.dat", "size_bytes": 10}])

    store_file = root / "save_vault.json"
    assert store_file.is_file()
    assert _mode(root) == 0o700
    assert _mode(store_file) == 0o600
    # 原子写不会留下临时文件
    assert list(root.glob(".save_vault_*")) == []


def test_store_roundtrip_structure_and_public_helpers(tmp_path):
    root = _root(tmp_path)
    assert sv.store_path(root) == os.path.join(os.path.realpath(root), "save_vault.json")
    assert sv.load_store(root) == {"version": sv.STORE_VERSION, "games": {}}

    snapshot = sv.add_snapshot(
        root,
        "game-1",
        [{"path": "saves/slot1.dat", "size_bytes": 10, "sha256": "abc"}],
        reason="auto_upload",
        source="tianyi",
        now=1760000000,
    )

    raw = _raw_store(root)
    assert raw["version"] == sv.STORE_VERSION
    assert list(raw["games"]) == ["game-1"]
    stored = raw["games"]["game-1"]["snapshots"]
    assert len(stored) == 1
    assert set(stored[0]) == {"id", "created_at", "reason", "source", "size_bytes", "files"}
    assert stored[0]["id"] == snapshot["id"]
    assert stored[0]["created_at"] == 1760000000
    assert stored[0]["reason"] == "auto_upload"
    assert stored[0]["source"] == "tianyi"
    assert stored[0]["size_bytes"] == 10
    assert stored[0]["files"] == [{"path": "saves/slot1.dat", "size_bytes": 10, "sha256": "abc"}]

    # 权限在后续写入后仍然保持
    sv.add_snapshot(root, "game-1", [{"path": "saves/slot2.dat", "size_bytes": 1}])
    assert _mode(root) == 0o700
    assert _mode(root / "save_vault.json") == 0o600
    assert list(root.glob(".save_vault_*")) == []


def test_atomic_write_failure_keeps_previous_index(tmp_path, monkeypatch):
    root = _root(tmp_path)
    first = sv.add_snapshot(root, "game-1", [{"path": "saves/a.dat", "size_bytes": 1}])
    before = (root / "save_vault.json").read_text(encoding="utf-8")

    def boom(source, target):
        raise OSError("replace failed")

    monkeypatch.setattr(sv, "_atomic_replace", boom)
    with pytest.raises(OSError):
        sv.add_snapshot(root, "game-1", [{"path": "saves/b.dat", "size_bytes": 2}])

    # 旧文件保持可读，且不会把半成品索引暴露给读者
    assert (root / "save_vault.json").read_text(encoding="utf-8") == before
    assert list(root.glob(".save_vault_*")) == []
    snapshots = sv.list_snapshots(root, "game-1")
    assert [item["id"] for item in snapshots] == [first["id"]]
    assert snapshots[0]["files"] == [{"path": "saves/a.dat", "size_bytes": 1, "sha256": ""}]


def test_corrupt_store_falls_back_empty_and_recovers(tmp_path):
    root = _root(tmp_path)
    root.mkdir(parents=True)
    (root / "save_vault.json").write_text("{not json at all", encoding="utf-8")

    assert sv.load_store(root) == {"version": sv.STORE_VERSION, "games": {}}
    assert sv.list_snapshots(root, "game-1") == []
    assert sv.get_snapshot(root, "game-1", "x") is None
    assert sv.prune(root, "game-1") == []

    # 损坏后仍可写入新索引，并在下次原子替换时覆盖坏文件
    snapshot = _add(root)
    assert _raw_store(root)["games"]["game-1"]["snapshots"][0]["id"] == snapshot["id"]


@pytest.mark.parametrize(
    "payload",
    [
        "[]",
        "null",
        '"text"',
        json.dumps({"version": 1, "games": []}),
        json.dumps({"version": 1, "games": "nope"}),
    ],
)
def test_invalid_store_structure_falls_back_empty(tmp_path, payload):
    root = _root(tmp_path)
    root.mkdir(parents=True)
    (root / "save_vault.json").write_text(payload, encoding="utf-8")
    assert sv.load_store(root)["games"] == {}


def test_invalid_snapshot_records_dropped_but_valid_kept(tmp_path):
    root = _root(tmp_path)
    _write_raw_store(
        root,
        {
            "version": 1,
            "games": {
                "good": {
                    "snapshots": [
                        _manual_snapshot("ok-1"),
                        {"id": ""},
                        "not-a-dict",
                        _manual_snapshot("ok-1"),  # 重复 id 丢弃
                    ]
                },
                "bad": {"snapshots": "nope"},
                "empty": {"snapshots": []},
                "not-dict": "nope",
            },
        },
    )
    loaded = sv.load_store(root)
    assert list(loaded["games"]) == ["good"]
    assert [item["id"] for item in loaded["games"]["good"]["snapshots"]] == ["ok-1"]


def test_missing_version_still_loads_games(tmp_path):
    root = _root(tmp_path)
    _write_raw_store(root, {"games": {"game-1": {"snapshots": [_manual_snapshot("s1")]}}})
    loaded = sv.load_store(root)
    assert loaded["version"] == sv.STORE_VERSION
    assert sv.list_snapshots(root, "game-1")[0]["id"] == "s1"


@pytest.mark.parametrize("root_value", ["", "   ", None])
def test_empty_root_rejected(root_value):
    with pytest.raises(ValueError):
        sv.store_path(root_value)
    with pytest.raises(ValueError):
        sv.add_snapshot(root_value, "game-1", [{"path": "a.dat", "size_bytes": 1}])


def test_root_pointing_to_file_rejected(tmp_path):
    file_root = tmp_path / "not-a-dir"
    file_root.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        sv.store_path(file_root)
    with pytest.raises(ValueError):
        sv.list_snapshots(file_root, "game-1")


# ---------------------------------------------------------------------------
# add / list / get
# ---------------------------------------------------------------------------


def test_add_snapshot_derives_size_and_sha256_from_local_files(tmp_path):
    root = _root(tmp_path)
    payload = b"hello save vault"
    _write(root, "saves/slot1.dat", payload)
    _write(root, "saves/nested/slot2.dat", b"two")

    snapshot = sv.add_snapshot(root, "game-1", ["saves/slot1.dat", "saves/nested/slot2.dat"])
    assert snapshot["size_bytes"] == len(payload) + 3
    by_path = {item["path"]: item for item in snapshot["files"]}
    assert by_path["saves/slot1.dat"]["size_bytes"] == len(payload)
    assert by_path["saves/slot1.dat"]["sha256"] == hashlib.sha256(payload).hexdigest()
    assert by_path["saves/nested/slot2.dat"]["sha256"] == hashlib.sha256(b"two").hexdigest()
    assert snapshot["reason"] == "manual"
    assert snapshot["source"] == "local"
    assert "manifest" not in snapshot
    assert isinstance(snapshot["id"], str) and len(snapshot["id"]) >= 16


def test_add_snapshot_accepts_caller_metadata_without_copying(tmp_path):
    root = _root(tmp_path)
    snapshot = sv.add_snapshot(
        root,
        "game-1",
        {
            "saves/slot1.dat": {"size_bytes": 10, "sha256": "deadbeef"},
            "saves/slot2.dat": 5,
        },
        reason="manual",
        source="restore",
    )
    assert snapshot["size_bytes"] == 15
    assert snapshot["files"] == [
        {"path": "saves/slot1.dat", "size_bytes": 10, "sha256": "deadbeef"},
        {"path": "saves/slot2.dat", "size_bytes": 5, "sha256": ""},
    ]
    # 不存在的文件也可以入库（只存元数据，不复制）
    assert not (root / "saves").exists()


def test_add_snapshot_single_path_string(tmp_path):
    snapshot = sv.add_snapshot(_root(tmp_path), "game-1", "saves/slot1.dat")
    assert [item["path"] for item in snapshot["files"]] == ["saves/slot1.dat"]


def test_add_snapshot_stores_manifest_copy(tmp_path):
    root = _root(tmp_path)
    manifest = {"schema": 2, "files": {"slot1": {"added": ["a"]}}}
    snapshot = sv.add_snapshot(
        root,
        "game-1",
        [{"path": "saves/slot1.dat", "size_bytes": 1}],
        manifest=manifest,
    )
    manifest["schema"] = 999  # 调用方后续修改不影响已存快照
    assert snapshot["manifest"] == {"schema": 2, "files": {"slot1": {"added": ["a"]}}}

    snapshot["manifest"]["schema"] = 7  # 返回值是副本
    assert sv.get_snapshot(root, "game-1", snapshot["id"])["manifest"]["schema"] == 2


def test_add_snapshot_empty_reason_source_use_defaults(tmp_path):
    snapshot = sv.add_snapshot(
        _root(tmp_path),
        "game-1",
        [{"path": "a.dat", "size_bytes": 1}],
        reason="   ",
        source="",
    )
    assert snapshot["reason"] == "manual"
    assert snapshot["source"] == "local"


def test_list_snapshots_newest_first_and_returns_copies(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    first = _add(root, now=base)
    second = _add(root, now=base + 60)
    third = _add(root, now=base + 120)

    listed = sv.list_snapshots(root, "game-1")
    assert [item["id"] for item in listed] == [third["id"], second["id"], first["id"]]

    listed[0]["files"].clear()
    listed[0]["reason"] = "hacked"
    assert sv.get_snapshot(root, "game-1", third["id"])["files"]
    assert sv.get_snapshot(root, "game-1", third["id"])["reason"] == "manual"


def test_same_second_snapshots_order_by_insertion(tmp_path):
    root = _root(tmp_path)
    ids = [_add(root, now=1760000000)["id"] for _ in range(3)]
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == list(reversed(ids))


def test_list_and_get_unknown_game_or_snapshot(tmp_path):
    root = _root(tmp_path)
    _add(root)
    assert sv.list_snapshots(root, "unknown-game") == []
    assert sv.list_snapshots(root, "") == []
    assert sv.get_snapshot(root, "unknown-game", "x") is None
    assert sv.get_snapshot(root, "game-1", "missing") is None
    assert sv.get_snapshot(root, "game-1", "") is None
    assert sv.get_snapshot(root, "", "") is None


def test_multiple_games_are_isolated(tmp_path):
    root = _root(tmp_path)
    snap_a = _add(root, "game-a", [{"path": "a.dat", "size_bytes": 1}])
    snap_b = _add(root, "game-b", [{"path": "b.dat", "size_bytes": 2}])
    assert [item["id"] for item in sv.list_snapshots(root, "game-a")] == [snap_a["id"]]
    assert [item["id"] for item in sv.list_snapshots(root, "game-b")] == [snap_b["id"]]
    raw = _raw_store(root)
    assert set(raw["games"]) == {"game-a", "game-b"}


@pytest.mark.parametrize("game_id", ["", "   ", None])
def test_add_snapshot_rejects_empty_game_id(tmp_path, game_id):
    with pytest.raises(ValueError):
        sv.add_snapshot(_root(tmp_path), game_id, [{"path": "a.dat", "size_bytes": 1}])


@pytest.mark.parametrize("files", [None, [], {}, "   "])
def test_add_snapshot_rejects_empty_files(tmp_path, files):
    with pytest.raises(ValueError):
        sv.add_snapshot(_root(tmp_path), "game-1", files)


@pytest.mark.parametrize(
    "bad_path",
    [
        "../evil.dat",
        "saves/../../evil.dat",
        "..",
        "/etc/passwd",
        "C:\\Windows\\system32\\evil.dll",
        "\\\\server\\share\\evil.dat",
        "~/.bashrc",
        "saves/evil\x00.dat",
        "saves/\nevil.dat",
        "",
        "   ",
        ".",
        "saves/./..",
    ],
)
def test_add_snapshot_rejects_path_escape(tmp_path, bad_path):
    with pytest.raises(ValueError):
        sv.add_snapshot(_root(tmp_path), "game-1", [{"path": bad_path, "size_bytes": 1}])


def test_add_snapshot_normalizes_relative_paths(tmp_path):
    snapshot = sv.add_snapshot(
        _root(tmp_path),
        "game-1",
        ["saves\\slot1.dat", "./saves//slot2.dat", "saves/./slot3.dat"],
    )
    assert [item["path"] for item in snapshot["files"]] == [
        "saves/slot1.dat",
        "saves/slot2.dat",
        "saves/slot3.dat",
    ]


def test_add_snapshot_rejects_duplicate_paths(tmp_path):
    with pytest.raises(ValueError):
        sv.add_snapshot(
            _root(tmp_path),
            "game-1",
            ["saves/a.dat", "./saves/a.dat"],
        )


def test_add_snapshot_rejects_non_serializable_manifest(tmp_path):
    with pytest.raises(ValueError):
        sv.add_snapshot(
            _root(tmp_path),
            "game-1",
            [{"path": "a.dat", "size_bytes": 1}],
            manifest={"path": tmp_path},
        )


def test_add_snapshot_rejects_symlink_escape(tmp_path):
    root = _root(tmp_path)
    root.mkdir(parents=True)
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"secret")
    os.symlink(outside, root / "link")

    with pytest.raises(ValueError):
        sv.add_snapshot(root, "game-1", ["link"])

    # 显式提供元数据时不读文件，仅登记路径本身（恢复计划阶段仍会拒绝逃逸）。
    snapshot = sv.add_snapshot(
        root,
        "game-1",
        [{"path": "link", "size_bytes": 6, "sha256": "abc"}],
    )
    assert snapshot["files"][0]["path"] == "link"


def test_rejected_add_does_not_touch_store(tmp_path):
    root = _root(tmp_path)
    first = _add(root)
    before = (root / "save_vault.json").read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        sv.add_snapshot(root, "game-1", ["../escape.dat"])
    assert (root / "save_vault.json").read_text(encoding="utf-8") == before
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [first["id"]]


def test_snapshot_cap_evicts_oldest(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    ids = []
    for index in range(sv.MAX_SNAPSHOTS_PER_GAME + 1):
        snapshot = _add(root, now=base + index)
        ids.append(snapshot["id"])

    snapshots = sv.list_snapshots(root, "game-1")
    assert len(snapshots) == sv.MAX_SNAPSHOTS_PER_GAME
    assert len(_raw_store(root)["games"]["game-1"]["snapshots"]) == sv.MAX_SNAPSHOTS_PER_GAME
    assert ids[0] not in {item["id"] for item in snapshots}
    assert snapshots[0]["id"] == ids[-1]
    assert snapshots[-1]["id"] == ids[1]


def test_add_snapshot_accepts_float_and_datetime_timestamps(tmp_path):
    from datetime import datetime

    root = _root(tmp_path)
    as_float = _add(root, now=1760000000.9)
    assert as_float["created_at"] == 1760000000
    as_datetime = _add(root, now=datetime.fromtimestamp(1760000100))
    assert as_datetime["created_at"] == 1760000100
    with pytest.raises(ValueError):
        _add(root, now="not-a-time")


# ---------------------------------------------------------------------------
# prune 保留策略
# ---------------------------------------------------------------------------


def _add_at(root, timestamps, game_id="game-1"):
    """按给定时间戳依次新增快照，返回 id 列表（与时间戳顺序一致）。"""
    ids = []
    for offset, timestamp in enumerate(timestamps):
        snapshot = sv.add_snapshot(
            root,
            game_id,
            [{"path": f"saves/slot{offset}.dat", "size_bytes": 1}],
            now=timestamp,
        )
        ids.append(snapshot["id"])
    return ids


def test_prune_keeps_recent_n_and_one_per_day(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    # 同一天 3 个、前一天 2 个、前两天 1 个
    ids = _add_at(root, [base, base - 60, base - 120, base - DAY, base - DAY - 60, base - 2 * DAY])
    a0, a1, a2, b1, b2, c1 = ids

    deleted = sv.prune(root, "game-1", keep=1, max_age_days=30, now=base)

    # b1 比 b2 新，每日保留规则留下 b1；删除按存储顺序（旧→新）返回
    assert deleted == [a1, a2, b2]
    kept = [item["id"] for item in sv.list_snapshots(root, "game-1")]
    assert kept == [a0, b1, c1]
    assert len(_raw_store(root)["games"]["game-1"]["snapshots"]) == 3


def test_prune_expires_snapshots_older_than_max_age(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    old, mid, recent = _add_at(root, [base - 40 * DAY, base - 35 * DAY, base - DAY])

    deleted = sv.prune(root, "game-1", keep=1, max_age_days=30, now=base)

    assert set(deleted) == {old, mid}
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [recent]


def test_prune_daily_window_boundary(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    inside, outside = _add_at(root, [base - 29 * DAY, base - 31 * DAY])

    deleted = sv.prune(root, "game-1", keep=0, max_age_days=30, now=base)

    assert deleted == [outside]
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [inside]


def test_prune_keep_zero_keeps_only_newest_per_day(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    ids = _add_at(root, [base - 3 * DAY, base - 3 * DAY - 60, base - 3 * DAY - 120])
    newest = ids[0]

    deleted = sv.prune(root, "game-1", keep=0, max_age_days=30, now=base)

    assert set(deleted) == {ids[1], ids[2]}
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [newest]


def test_prune_none_disables_age_window(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    # 400 天前的同一天两个快照 + 更早的另一天快照：禁用年龄窗口后每天保留最新一个
    newest, same_day_older, other_day = _add_at(
        root,
        [base - 400 * DAY, base - 400 * DAY - 60, base - 500 * DAY],
    )

    deleted = sv.prune(root, "game-1", keep=0, max_age_days=None, now=base)

    assert deleted == [same_day_older]
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [newest, other_day]


def test_prune_returns_empty_when_nothing_to_delete(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    ids = _add_at(root, [base, base - 60, base - 120])
    assert sv.prune(root, "game-1", now=base) == []
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == ids


def test_prune_unknown_or_empty_game_returns_empty(tmp_path):
    root = _root(tmp_path)
    _add(root)
    assert sv.prune(root, "unknown-game") == []
    assert sv.prune(root, "") == []
    assert sv.prune(root, "game-1", keep=10) == []


def test_prune_does_not_touch_other_games(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    keep_a = _add(root, "game-a", now=base)
    old_a = _add(root, "game-a", now=base - 60)
    keep_b = _add(root, "game-b", now=base)

    deleted = sv.prune(root, "game-a", keep=1, max_age_days=30, now=base)

    assert deleted == [old_a["id"]]
    assert [item["id"] for item in sv.list_snapshots(root, "game-a")] == [keep_a["id"]]
    assert [item["id"] for item in sv.list_snapshots(root, "game-b")] == [keep_b["id"]]


def test_prune_drops_empty_game_record(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    _add(root, now=base - 400 * DAY)
    deleted = sv.prune(root, "game-1", keep=0, max_age_days=30, now=base)
    assert len(deleted) == 1
    assert _raw_store(root)["games"] == {}


# ---------------------------------------------------------------------------
# delete_snapshot
# ---------------------------------------------------------------------------


def test_delete_snapshot_removes_and_reports(tmp_path):
    root = _root(tmp_path)
    first = _add(root)
    second = _add(root)

    assert sv.delete_snapshot(root, "game-1", second["id"]) is True
    assert sv.get_snapshot(root, "game-1", second["id"]) is None
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [first["id"]]

    assert sv.delete_snapshot(root, "game-1", first["id"]) is True
    assert sv.list_snapshots(root, "game-1") == []
    assert _raw_store(root)["games"] == {}


def test_delete_snapshot_unknown_returns_false(tmp_path):
    root = _root(tmp_path)
    _add(root)
    assert sv.delete_snapshot(root, "game-1", "missing") is False
    assert sv.delete_snapshot(root, "unknown-game", "missing") is False
    assert sv.delete_snapshot(root, "", "") is False
    assert len(sv.list_snapshots(root, "game-1")) == 1


def test_delete_snapshot_keeps_other_games(tmp_path):
    root = _root(tmp_path)
    snap_a = _add(root, "game-a")
    snap_b = _add(root, "game-b")
    assert sv.delete_snapshot(root, "game-a", snap_a["id"]) is True
    assert sv.list_snapshots(root, "game-a") == []
    assert [item["id"] for item in sv.list_snapshots(root, "game-b")] == [snap_b["id"]]


# ---------------------------------------------------------------------------
# build_restore_plan
# ---------------------------------------------------------------------------


def _plan_fixture(tmp_path):
    """构造 root + 允许根 + 恢复目标目录。"""
    root = _root(tmp_path)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = allowed / "Game"
    snapshot = sv.add_snapshot(
        root,
        "game-1",
        [
            {"path": "saves/slot1.dat", "size_bytes": 10, "sha256": "aa"},
            {"path": "saves/slot2.dat", "size_bytes": 20, "sha256": "bb"},
        ],
        reason="auto_upload",
        source="local",
        now=1760000000,
    )
    return root, allowed, target, snapshot


def test_restore_plan_valid_paths_and_no_writes(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)

    plan = sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], target)

    assert plan["valid"] is True
    assert plan["errors"] == []
    assert plan["game_id"] == "game-1"
    assert plan["snapshot_id"] == snapshot["id"]
    assert plan["created_at"] == 1760000000
    assert plan["reason"] == "auto_upload"
    assert plan["target_root"] == os.path.realpath(target)
    assert plan["allowed_roots"] == [os.path.realpath(allowed)]
    assert plan["file_count"] == 2
    assert plan["total_size_bytes"] == 30
    assert [item["path"] for item in plan["files"]] == ["saves/slot1.dat", "saves/slot2.dat"]
    assert plan["files"][0]["target_path"] == os.path.join(os.path.realpath(target), "saves", "slot1.dat")
    assert plan["conflicts"] == []
    assert plan["overwrites"] == []
    assert plan["backup"] == []
    assert plan["requires_backup"] is False
    # 只生成计划，不创建目录 / 不写文件
    assert not target.exists()


def test_restore_plan_detects_conflicts_and_suggests_backup(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    existing = target / "saves" / "slot1.dat"
    existing.parent.mkdir(parents=True)
    existing.write_bytes(b"old-save")

    plan = sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], target)

    assert plan["valid"] is True
    assert plan["conflicts"] == [str(existing)]
    assert plan["overwrites"] == [str(existing)]
    assert plan["requires_backup"] is True
    assert len(plan["backup"]) == 1
    assert plan["backup"][0]["path"] == str(existing)
    assert plan["backup"][0]["backup_to"].startswith(str(existing))
    assert plan["backup_suggestion"] == plan["backup"]
    # 计划阶段不改动已有文件
    assert existing.read_bytes() == b"old-save"


def test_restore_plan_directory_conflict_is_reported(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    (target / "saves" / "slot1.dat").mkdir(parents=True)

    plan = sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], target)

    expected = os.path.join(os.path.realpath(target), "saves", "slot1.dat")
    assert plan["valid"] is False
    assert plan["errors"]
    assert expected in plan["conflicts"]
    assert expected not in plan["overwrites"]
    assert plan["backup"] == []


def test_restore_plan_accepts_single_allowed_root_string(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    plan = sv.build_restore_plan(root, "game-1", snapshot["id"], str(allowed), str(target))
    assert plan["valid"] is True


def test_restore_plan_target_must_be_inside_allowed_roots(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    outside = tmp_path / "outside"
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], outside)


@pytest.mark.parametrize("allowed_roots", [None, [], ["   "]])
def test_restore_plan_requires_allowed_roots(tmp_path, allowed_roots):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", snapshot["id"], allowed_roots, target)


def test_restore_plan_unknown_snapshot_raises(tmp_path):
    root, allowed, target, snapshot = _plan_fixture(tmp_path)
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", "missing", [allowed], target)
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "unknown-game", snapshot["id"], [allowed], target)
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], "")


@pytest.mark.parametrize("bad_path", ["../evil.dat", "/etc/passwd", "saves/../../evil.dat"])
def test_restore_plan_rejects_tampered_escape_paths(tmp_path, bad_path):
    root = _root(tmp_path)
    _write_raw_store(
        root,
        {
            "version": 1,
            "games": {
                "game-1": {"snapshots": [_manual_snapshot("tampered", files=[bad_path])]}
            },
        },
    )
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    target = allowed / "Game"
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", "tampered", [allowed], target)


def test_restore_plan_rejects_symlink_escape(tmp_path):
    root = _root(tmp_path)
    allowed = tmp_path / "allowed"
    target = allowed / "Game"
    target.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "evil.dat").write_bytes(b"secret")
    os.symlink(outside, target / "link")

    snapshot = sv.add_snapshot(
        root,
        "game-1",
        [{"path": "link/evil.dat", "size_bytes": 6, "sha256": "abc"}],
    )
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], target)


def test_restore_plan_duplicate_targets_reported(tmp_path):
    root = _root(tmp_path)
    _write_raw_store(
        root,
        {
            "version": 1,
            "games": {
                "game-1": {
                    "snapshots": [_manual_snapshot("dup", files=["saves/a.dat", "saves/a.dat"])]
                }
            },
        },
    )
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    plan = sv.build_restore_plan(root, "game-1", "dup", [allowed], allowed / "Game")
    assert plan["valid"] is False
    assert plan["errors"]


# ---------------------------------------------------------------------------
# 并发基本正确性
# ---------------------------------------------------------------------------


def test_concurrent_add_snapshots_preserve_all(tmp_path):
    root = _root(tmp_path)
    workers = 8
    per_worker = 5
    barrier = threading.Barrier(workers)
    errors = []

    def worker(index):
        try:
            barrier.wait(timeout=10)
            for offset in range(per_worker):
                sv.add_snapshot(
                    root,
                    "game-1",
                    [{"path": f"saves/w{index}-{offset}.dat", "size_bytes": index + offset}],
                    reason=f"worker-{index}",
                )
                sv.list_snapshots(root, "game-1")
        except BaseException as exc:  # noqa: BLE001 - 收集线程异常交给主线程断言
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(index,)) for index in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    snapshots = sv.list_snapshots(root, "game-1")
    assert len(snapshots) == workers * per_worker
    ids = {item["id"] for item in snapshots}
    assert len(ids) == workers * per_worker
    raw = _raw_store(root)
    assert len(raw["games"]["game-1"]["snapshots"]) == workers * per_worker
    assert _mode(root / "save_vault.json") == 0o600


def test_concurrent_read_write_and_delete(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    seed_ids = [_add(root, now=base + index)["id"] for index in range(4)]
    errors = []
    barrier = threading.Barrier(3)

    def reader():
        try:
            barrier.wait(timeout=10)
            for _ in range(25):
                assert sv.list_snapshots(root, "game-1") is not None
                sv.get_snapshot(root, "game-1", seed_ids[0])
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    def writer():
        try:
            barrier.wait(timeout=10)
            for index in range(10):
                _add(root, now=base + 100 + index)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=reader), threading.Thread(target=reader), threading.Thread(target=writer)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)

    assert errors == []
    snapshots = sv.list_snapshots(root, "game-1")
    assert len(snapshots) == 14
    json.loads((root / "save_vault.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 额外安全/边界校验
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_game_id",
    ["../game", "a/../../game", "/etc/game", "\\\\server\\share\\game", "C:\\game", "~game"],
)
def test_add_snapshot_rejects_path_like_game_id(tmp_path, bad_game_id):
    with pytest.raises(ValueError):
        sv.add_snapshot(_root(tmp_path), bad_game_id, [{"path": "a.dat", "size_bytes": 1}])


def test_restore_plan_rejects_target_root_that_is_a_file(tmp_path):
    root, allowed, _target, snapshot = _plan_fixture(tmp_path)
    target_file = allowed / "not-a-dir"
    target_file.write_text("x", encoding="utf-8")
    with pytest.raises(ValueError):
        sv.build_restore_plan(root, "game-1", snapshot["id"], [allowed], target_file)


def test_prune_non_positive_max_age_disables_age_window(tmp_path):
    root = _root(tmp_path)
    base = _base_ts()
    ids = _add_at(root, [base - 400 * DAY, base - 400 * DAY - 60])
    # 0 与 None 一样视为「不启用年龄窗口」：只按每日一份淘汰同日旧快照
    deleted = sv.prune(root, "game-1", keep=0, max_age_days=0, now=base)
    assert deleted == [ids[1]]
    assert [item["id"] for item in sv.list_snapshots(root, "game-1")] == [ids[0]]


def test_add_snapshot_accepts_tuple_path_size_pairs(tmp_path):
    snapshot = sv.add_snapshot(
        _root(tmp_path),
        "game-1",
        [("saves/a.dat", {"size_bytes": 3, "sha256": "aa"}), ("saves/b.dat", 4)],
    )
    assert snapshot["files"] == [
        {"path": "saves/a.dat", "size_bytes": 3, "sha256": "aa"},
        {"path": "saves/b.dat", "size_bytes": 4, "sha256": ""},
    ]
    assert snapshot["size_bytes"] == 7
