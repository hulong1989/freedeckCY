# -*- coding: utf-8 -*-
"""云存档恢复冲突处理离线测试（plan 冲突明细 / overwrite·skip·keep_both / RPC 契约）。

全部使用临时目录与假云盘下载替身，不触碰用户真实存档：

- ``plan_cloud_save_restore`` 返回逐文件冲突明细（大小/mtime/存在性）、200 条上限与兼容字段；
- ``apply_cloud_save_restore`` 三种 ``conflict_policy``：覆盖（默认，先备份）、跳过、保留两份；
- keep_both 副本命名（UTC 时间戳、扩展名保留、重名避让、同目录、路径安全）；
- 返回字段契约、旧调用兼容、大小上限与执行期路径越界校验；
- main.py / tianyi_http.py 的 RPC 转发契约。
"""

from __future__ import annotations

import asyncio
import inspect
import json
import os
import re
import sys
import time
import types
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

import pytest

import cloud_save_restore_flow
import config
from tianyi_client import TianyiApiError
from tianyi_service import TianyiService

CONFLICT_LIMIT = 200
REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 替身：绕过 __init__ 的真实 TianyiService + 假云盘下载 / 状态落盘
# ---------------------------------------------------------------------------


class _FakeStore:
    def __init__(self) -> None:
        self.login = type("Login", (), {"cookie": "UID=fake-cookie"})()
        self.installed_games: List[Any] = []
        self.last_results: List[Dict[str, Any]] = []

    def set_cloud_save_restore_last_result(self, payload: Dict[str, Any]) -> None:
        self.last_results.append(dict(payload))

    def save(self) -> None:
        pass


class FakeRestoreService(TianyiService):
    """真实 plan/apply 逻辑 + 假云端下载/目标解析/状态落盘，不读写真实用户目录。"""

    def __init__(
        self,
        tmp_path: Path,
        *,
        entries: Sequence[Dict[str, Any]],
        extract_dir: Path,
        target_candidates: Sequence[str] = (),
    ) -> None:
        self.store = _FakeStore()
        self._cloud_save_restore_lock = asyncio.Lock()
        self._cloud_save_restore_plan: Dict[str, Any] = {}
        self._cloud_save_restore_state: Dict[str, Any] = {}
        self.tmp_path = Path(tmp_path)
        self.extract_dir = Path(extract_dir)
        self.entries = [dict(item) for item in entries]
        self.target_candidates = [str(item) for item in target_candidates]
        self.download_calls: List[Dict[str, Any]] = []
        self.cleanup_calls: List[str] = []
        self.playtime_calls: List[Dict[str, Any]] = []
        self.prune_calls = 0
        self.bundle: Dict[str, Any] = {
            "temp_dir": str(self.tmp_path / "restore-temp"),
            "archive_path": str(self.tmp_path / "restore-temp" / "version.7z"),
            "extract_dir": str(self.extract_dir),
            "manifest": {},
            "entries": self.entries,
            "version_name": "20260115_123456.7z",
            "game_key": "demo",
        }

    async def check_login_state(self):
        return (True, "fake-user", "ok")

    async def _download_and_extract_cloud_restore_version(
        self, *, cookie: str, game_key: str, version_name: str
    ) -> Dict[str, Any]:
        self.download_calls.append(
            {"cookie": cookie, "game_key": game_key, "version_name": version_name}
        )
        return dict(self.bundle)

    def _resolve_current_compat_user_dir(self, game_id: str) -> str:
        return ""

    def _resolve_cloud_restore_target_candidates(self, **kwargs) -> Dict[str, Any]:
        return {"candidates": list(self.target_candidates), "diagnostics": {}}

    async def _set_cloud_save_restore_state(self, **patch: Any) -> Dict[str, Any]:
        self._cloud_save_restore_state.update(patch)
        return dict(self._cloud_save_restore_state)

    async def _clear_cloud_save_restore_plan(self) -> None:
        plan = dict(self._cloud_save_restore_plan or {})
        self._cloud_save_restore_plan = {}
        self._cleanup_cloud_save_temp_paths(list(plan.get("temp_paths") or []))

    def _cleanup_cloud_save_temp_paths(self, temp_paths: Sequence[str]) -> None:
        self.cleanup_calls.extend(str(item) for item in list(temp_paths or []))

    async def _merge_cloud_restore_playtime(self, **kwargs) -> Dict[str, Any]:
        self.playtime_calls.append(dict(kwargs))
        return {"merged": True, "reason": "", "message": "已合并云端游玩时长"}

    def _prune_cloud_save_backups(self, keep: int = 10) -> None:
        self.prune_calls += 1


@pytest.fixture()
def isolated_send_dir(tmp_path: Path, monkeypatch) -> Path:
    """把覆盖前备份目录隔离到 tmp_path，绝不写用户真实 ~/.local/share。"""
    send_dir = tmp_path / "decky-send"
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(send_dir))
    return send_dir


def _prepare_restore(
    tmp_path: Path,
    *,
    cloud_files: Dict[str, bytes],
    local_files: Optional[Dict[str, bytes]] = None,
    entry_name: str = "DemoGame",
    target_name: str = "DemoGame",
):
    """构造一个 PC 存档项：云端解压目录 + 本地目标目录（可用已有本地文件制造冲突）。"""
    target = tmp_path / target_name
    target.mkdir(parents=True, exist_ok=True)
    extract = tmp_path / "extract"
    game_dir = extract / entry_name
    game_dir.mkdir(parents=True, exist_ok=True)
    for rel_path, content in cloud_files.items():
        path = game_dir / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    for rel_path, content in (local_files or {}).items():
        path = target / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
    entry = {
        "entry_id": "e1",
        "entry_name": entry_name,
        "archive_rel_path": entry_name,
        "source_path": "",
    }
    service = FakeRestoreService(
        tmp_path,
        entries=[entry],
        extract_dir=extract,
        target_candidates=[str(target)],
    )
    return service, target, extract


async def _plan(service: FakeRestoreService, **overrides) -> Dict[str, Any]:
    params: Dict[str, Any] = {
        "game_id": "demo-1",
        "game_key": "demo",
        "game_title": "Demo Game",
        "version_name": "20260115_123456.7z",
        "selected_entry_ids": [],
    }
    params.update(overrides)
    return await service.plan_cloud_save_restore(**params)


async def _apply(
    service: FakeRestoreService,
    plan_id: str,
    *,
    policy: Optional[str] = None,
    confirm: bool = False,
) -> Dict[str, Any]:
    kwargs: Dict[str, Any] = {"plan_id": plan_id, "confirm_overwrite": confirm}
    if policy is not None:
        kwargs["conflict_policy"] = policy
    return await service.apply_cloud_save_restore(**kwargs)


REQUIRED_RESULT_FIELDS = {
    "status",
    "reason",
    "message",
    "game_id",
    "game_key",
    "game_title",
    "version_name",
    "target_dir",
    "selected_entry_ids",
    "restored_files",
    "restored_entries",
    "conflicts_overwritten",
    "backed_up_files",
    "backup_suffix",
    "backup_dir",
    "conflict_policy",
    "skipped_conflicts",
    "skipped_conflicts_count",
    "kept_both",
    "kept_both_count",
    "results",
    "diagnostics",
    "finished_at",
}


def _assert_result_contract(result: Dict[str, Any]) -> None:
    """恢复结果必须保留既有字段，并补齐冲突策略相关字段。"""
    missing = REQUIRED_RESULT_FIELDS - set(result)
    assert not missing, f"恢复结果缺少字段：{sorted(missing)}"
    assert isinstance(result["skipped_conflicts"], list)
    assert isinstance(result["kept_both"], list)
    assert isinstance(result["skipped_conflicts_count"], int)
    assert isinstance(result["kept_both_count"], int)
    assert result["skipped_conflicts_count"] >= len(result["skipped_conflicts"])
    assert result["kept_both_count"] >= len(result["kept_both"])
    assert result["conflict_policy"] in {"overwrite", "skip", "keep_both"}


def _assert_conflict_row(row: Dict[str, Any]) -> None:
    assert set(row) >= {
        "rel_path",
        "local_size",
        "local_mtime",
        "cloud_size",
        "cloud_mtime",
        "local_exists",
        "cloud_exists",
    }
    assert isinstance(row["rel_path"], str) and row["rel_path"]
    assert "\\" not in row["rel_path"] and ".." not in row["rel_path"].split("/")
    for key in ("local_size", "local_mtime", "cloud_size", "cloud_mtime"):
        assert isinstance(row[key], int) and row[key] >= 0, (key, row[key])
    assert isinstance(row["local_exists"], bool)
    assert isinstance(row["cloud_exists"], bool)


def _backup_files(service: FakeRestoreService) -> List[Path]:
    root = Path(config.DECKY_SEND_DIR) / "backups"
    if not root.is_dir():
        return []
    return [path for path in root.rglob("*") if path.is_file()]


# ---------------------------------------------------------------------------
# 1) 恢复计划：冲突明细与兼容字段
# ---------------------------------------------------------------------------


def test_plan_returns_per_file_conflict_details(tmp_path: Path, isolated_send_dir: Path) -> None:
    async def scenario() -> None:
        local_ts = 1700000000
        cloud_ts = 1700000100
        local_bytes = b"local-1"
        cloud_bytes = b"cloud-version-2"
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": cloud_bytes, "fresh.dat": b"cloud-fresh"},
            local_files={"save.dat": local_bytes},
        )
        os.utime(target / "save.dat", (local_ts, local_ts))
        cloud_file = Path(service.extract_dir) / "DemoGame" / "save.dat"
        os.utime(cloud_file, (cloud_ts, cloud_ts))

        plan = await _plan(service)
        assert plan["accepted"] is True, plan
        assert plan["requires_confirmation"] is True
        assert plan["conflict_count"] == 1
        assert plan["conflict_samples"] == [os.path.realpath(str(target / "save.dat"))]
        assert isinstance(plan["conflicts"], list) and len(plan["conflicts"]) == 1

        row = plan["conflicts"][0]
        _assert_conflict_row(row)
        assert row == {
            "rel_path": "save.dat",
            "local_size": len(local_bytes),
            "local_mtime": local_ts,
            "cloud_size": len(cloud_bytes),
            "cloud_mtime": cloud_ts,
            "local_exists": True,
            "cloud_exists": True,
        }
        assert plan["restorable_files"] == 2

        # 状态快照也携带同一份冲突明细，供设置页刷新后展示。
        status = await service.get_cloud_save_restore_status()
        assert status["state"]["conflicts"] == [row]

    asyncio.run(scenario())


def test_plan_without_conflicts_returns_empty_details(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, _target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud"},
            local_files={},
        )
        plan = await _plan(service)
        assert plan["accepted"] is True
        assert plan["requires_confirmation"] is False
        assert plan["conflict_count"] == 0
        assert plan["conflict_samples"] == []
        assert plan["conflicts"] == []
        assert plan["restorable_files"] == 1

    asyncio.run(scenario())


def test_conflict_detail_presence_flags_for_missing_sides(tmp_path: Path) -> None:
    """明细字段对缺失的本地/云端一侧也要给出明确存在性与 0 值，不抛异常。"""
    service = TianyiService.__new__(TianyiService)
    local = tmp_path / "local.dat"
    local.write_bytes(b"local")
    cloud = tmp_path / "cloud.dat"
    cloud.write_bytes(b"cloud-data")
    missing = tmp_path / "missing.dat"
    os.utime(local, (1700000000, 1700000000))
    os.utime(cloud, (1700000100, 1700000100))

    both = service._build_restore_conflict_detail(
        src_file=str(cloud), dst_file=str(local), rel_path="save.dat"
    )
    assert both == {
        "rel_path": "save.dat",
        "local_size": 5,
        "local_mtime": 1700000000,
        "cloud_size": 10,
        "cloud_mtime": 1700000100,
        "local_exists": True,
        "cloud_exists": True,
    }

    only_cloud = service._build_restore_conflict_detail(
        src_file=str(cloud), dst_file=str(missing), rel_path="fresh.dat"
    )
    assert only_cloud["local_exists"] is False
    assert only_cloud["cloud_exists"] is True
    assert only_cloud["local_size"] == 0 and only_cloud["local_mtime"] == 0
    assert only_cloud["cloud_size"] == 10 and only_cloud["cloud_mtime"] == 1700000100

    only_local = service._build_restore_conflict_detail(
        src_file=str(missing), dst_file=str(local), rel_path="old.dat"
    )
    assert only_local["local_exists"] is True
    assert only_local["cloud_exists"] is False
    assert only_local["local_size"] == 5 and only_local["local_mtime"] == 1700000000
    assert only_local["cloud_size"] == 0 and only_local["cloud_mtime"] == 0


def test_plan_conflict_details_are_capped_while_count_reports_total(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        total = CONFLICT_LIMIT + 5
        cloud_files = {f"slot_{index:03d}.sav": b"cloud" for index in range(total)}
        local_files = {f"slot_{index:03d}.sav": b"local" for index in range(total)}
        service, _target, _extract = _prepare_restore(
            tmp_path, cloud_files=cloud_files, local_files=local_files
        )
        plan = await _plan(service)
        assert plan["accepted"] is True
        assert plan["conflict_count"] == total
        assert plan["requires_confirmation"] is True
        assert len(plan["conflicts"]) == CONFLICT_LIMIT
        assert len(plan["conflict_samples"]) == 16
        assert plan["restorable_files"] == total
        rel_paths = [row["rel_path"] for row in plan["conflicts"]]
        assert rel_paths == sorted(rel_paths)
        assert len(set(rel_paths)) == CONFLICT_LIMIT
        for row in plan["conflicts"]:
            _assert_conflict_row(row)
            assert row["local_exists"] is True and row["cloud_exists"] is True

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2) overwrite（默认）：旧调用兼容 + 先备份再覆盖
# ---------------------------------------------------------------------------


def test_overwrite_default_cancels_without_confirm_then_backs_up_and_overwrites(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2", "new.dat": b"cloud-new"},
            local_files={"save.dat": b"local-1"},
        )

        # 旧调用：不传 conflict_policy、不确认 → 取消且不写盘。
        plan = await _plan(service)
        assert plan["requires_confirmation"] is True
        cancelled = await _apply(service, plan["plan_id"])
        _assert_result_contract(cancelled)
        assert cancelled["status"] == "cancelled"
        assert cancelled["reason"] == "user_cancelled"
        assert cancelled["conflict_policy"] == "overwrite"
        assert cancelled["restored_files"] == 0
        assert cancelled["skipped_conflicts_count"] == 0
        assert cancelled["kept_both_count"] == 0
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert not (target / "new.dat").exists()
        assert service.store.last_results[-1]["status"] == "cancelled"
        assert service._cloud_save_restore_plan == {}

        # 旧调用：不传 conflict_policy，confirm_overwrite=True → 覆盖并备份。
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"], confirm=True)
        _assert_result_contract(result)
        assert result["status"] == "success", result
        assert result["conflict_policy"] == "overwrite"
        assert result["restored_files"] == 2
        assert result["restored_entries"] == 1
        assert result["backed_up_files"] == 1
        assert result["conflicts_overwritten"] == 1
        assert result["skipped_conflicts"] == []
        assert result["skipped_conflicts_count"] == 0
        assert result["kept_both"] == []
        assert result["kept_both_count"] == 0
        assert (target / "save.dat").read_bytes() == b"cloud-version-2"
        assert (target / "new.dat").read_bytes() == b"cloud-new"
        assert not list(target.rglob("*.cloud-*"))
        assert not list(target.rglob("*.tmp"))

        backup_files = _backup_files(service)
        assert [path.read_bytes() for path in backup_files] == [b"local-1"]
        assert str(Path(result["backup_dir"])) == str(isolated_send_dir / "backups" / result["backup_suffix"])
        assert result["backup_suffix"].startswith("cloud-save-")
        assert service.prune_calls == 1
        assert result["results"][0]["status"] == "restored"
        assert result["results"][0]["restored_files"] == 2
        assert result["results"][0]["skipped_conflicts_count"] == 0
        assert result["results"][0]["kept_both_count"] == 0
        assert service._cloud_save_restore_plan == {}

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 3) skip：本地存在则跳过，不覆盖、不备份
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("confirm", [False, True])
def test_skip_policy_skips_existing_and_restores_missing(
    tmp_path: Path, isolated_send_dir: Path, confirm: bool
) -> None:
    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2", "sub/new.dat": b"cloud-new"},
            local_files={"save.dat": b"local-1"},
        )
        plan = await _plan(service)
        assert plan["requires_confirmation"] is True

        # skip 不覆盖本地：即使不传 confirm_overwrite 也应直接执行。
        result = await _apply(service, plan["plan_id"], policy="skip", confirm=confirm)
        _assert_result_contract(result)
        assert result["status"] == "success", result
        assert result["conflict_policy"] == "skip"
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert (target / "sub" / "new.dat").read_bytes() == b"cloud-new"
        assert result["restored_files"] == 1
        assert result["restored_entries"] == 1
        assert result["backed_up_files"] == 0
        assert result["conflicts_overwritten"] == 0
        assert result["kept_both"] == []
        assert result["kept_both_count"] == 0
        assert result["skipped_conflicts_count"] == 1
        assert len(result["skipped_conflicts"]) == 1

        skipped = result["skipped_conflicts"][0]
        _assert_conflict_row(skipped)
        assert skipped["rel_path"] == "save.dat"
        assert skipped["local_size"] == len(b"local-1")
        assert skipped["cloud_size"] == len(b"cloud-version-2")
        assert skipped["local_exists"] is True and skipped["cloud_exists"] is True
        assert skipped["local_mtime"] > 0 and skipped["cloud_mtime"] > 0
        # 被跳过的本地文件保持原 mtime/content，没有被备份或改写。
        assert not list(target.rglob("*.cloud-*"))
        assert not (isolated_send_dir / "backups").exists()
        assert service.prune_calls == 0
        assert result["results"][0]["status"] == "restored"
        assert result["results"][0]["restored_files"] == 1
        assert result["results"][0]["skipped_conflicts_count"] == 1
        assert "跳过 1" in result["message"]

    asyncio.run(scenario())


def test_skip_policy_all_conflicts_restores_nothing(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2"},
            local_files={"save.dat": b"local-1"},
        )
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"], policy="skip")
        _assert_result_contract(result)
        assert result["status"] == "success"
        assert result["restored_files"] == 0
        assert result["restored_entries"] == 0
        assert result["skipped_conflicts_count"] == 1
        assert result["results"][0]["status"] == "skipped"
        assert result["results"][0]["skipped_conflicts_count"] == 1
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert not (isolated_send_dir / "backups").exists()
        assert service.prune_calls == 0

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4) keep_both：本地不动，云端写同目录 UTC 时间戳副本
# ---------------------------------------------------------------------------


def test_keep_both_policy_writes_timestamped_copies_next_to_local(
    tmp_path: Path, isolated_send_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        cloud_save_restore_flow, "_cloud_restore_utc_timestamp", lambda: "20260115_120000"
    )
    stamp = "20260115_120000"

    async def scenario() -> None:
        local_files = {
            "save.dat": b"local-save",
            "noext": b"local-noext",
            "a.b.c": b"local-multi",
            "sub/nested.dat": b"local-nested",
        }
        cloud_files = {
            "save.dat": b"cloud-save",
            "noext": b"cloud-noext",
            "a.b.c": b"cloud-multi",
            "sub/nested.dat": b"cloud-nested",
            "fresh.bin": b"cloud-fresh",
        }
        service, target, _extract = _prepare_restore(
            tmp_path, cloud_files=cloud_files, local_files=local_files
        )
        plan = await _plan(service)
        assert plan["conflict_count"] == 4

        result = await _apply(service, plan["plan_id"], policy="keep_both")
        _assert_result_contract(result)
        assert result["status"] == "success", result
        assert result["conflict_policy"] == "keep_both"
        assert result["backed_up_files"] == 0
        assert result["conflicts_overwritten"] == 0
        assert result["skipped_conflicts"] == []
        assert result["skipped_conflicts_count"] == 0
        assert result["restored_files"] == 1
        assert result["restored_entries"] == 1
        assert result["kept_both_count"] == 4
        assert len(result["kept_both"]) == 4
        assert (target / "fresh.bin").read_bytes() == b"cloud-fresh"
        assert not (isolated_send_dir / "backups").exists()
        assert service.prune_calls == 0

        # 本地文件内容全部保持不动。
        for rel_path, content in local_files.items():
            assert (target / rel_path).read_bytes() == content

        expected_copies = {
            "save.dat": f"save.cloud-{stamp}.dat",
            "noext": f"noext.cloud-{stamp}",
            "a.b.c": f"a.b.cloud-{stamp}.c",
            "sub/nested.dat": f"sub/nested.cloud-{stamp}.dat",
        }
        for rel_path, copy_rel in expected_copies.items():
            copy_path = target / copy_rel
            assert copy_path.read_bytes() == cloud_files[rel_path], rel_path
            assert copy_path.parent == (target / rel_path).parent, rel_path

        rows = {row["rel_path"]: row for row in result["kept_both"]}
        assert set(rows) == set(local_files)
        for rel_path, copy_rel in expected_copies.items():
            row = rows[rel_path]
            _assert_conflict_row(row)
            assert row["copy_rel_path"] == copy_rel
            assert row["copy_path"] == str(target / copy_rel)
            assert Path(row["copy_path"]).parent == (target / rel_path).parent
            assert row["local_size"] == len(local_files[rel_path])
            assert row["cloud_size"] == len(cloud_files[rel_path])
            assert row["local_exists"] is True and row["cloud_exists"] is True
            assert row["local_mtime"] > 0 and row["cloud_mtime"] > 0

        assert not list(target.rglob("*.tmp"))
        assert result["results"][0]["status"] == "restored"
        assert result["results"][0]["restored_files"] == 1
        assert result["results"][0]["kept_both_count"] == 4

    asyncio.run(scenario())


def test_keep_both_all_conflicts_reports_kept_status(
    tmp_path: Path, isolated_send_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        cloud_save_restore_flow, "_cloud_restore_utc_timestamp", lambda: "20260115_120000"
    )

    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2"},
            local_files={"save.dat": b"local-1"},
        )
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"], policy="keep_both")
        _assert_result_contract(result)
        assert result["status"] == "success"
        assert result["restored_files"] == 0
        assert result["restored_entries"] == 0
        assert result["kept_both_count"] == 1
        assert result["results"][0]["status"] == "kept_both"
        assert result["results"][0]["kept_both_count"] == 1
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert (target / "save.cloud-20260115_120000.dat").read_bytes() == b"cloud-version-2"

    asyncio.run(scenario())


def test_keep_both_collision_uses_next_suffix_and_never_overwrites(
    tmp_path: Path, isolated_send_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(
        cloud_save_restore_flow, "_cloud_restore_utc_timestamp", lambda: "20260115_120000"
    )
    stamp = "20260115_120000"

    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2"},
            local_files={"save.dat": b"local-1"},
        )
        # 预置同名时间戳副本（模拟重复恢复 / 上次残留），必须继续避让而不是覆盖。
        (target / f"save.cloud-{stamp}.dat").write_bytes(b"existing-copy-1")
        (target / f"save.cloud-{stamp}-2.dat").write_bytes(b"existing-copy-2")

        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"], policy="keep_both")
        _assert_result_contract(result)
        assert result["status"] == "success"
        assert result["kept_both_count"] == 1
        row = result["kept_both"][0]
        assert row["copy_rel_path"] == f"save.cloud-{stamp}-3.dat"
        assert row["copy_path"] == str(target / f"save.cloud-{stamp}-3.dat")
        assert (target / f"save.cloud-{stamp}-3.dat").read_bytes() == b"cloud-version-2"
        assert (target / f"save.cloud-{stamp}.dat").read_bytes() == b"existing-copy-1"
        assert (target / f"save.cloud-{stamp}-2.dat").read_bytes() == b"existing-copy-2"
        assert (target / "save.dat").read_bytes() == b"local-1"

    asyncio.run(scenario())


def test_exclusive_atomic_copy_refuses_existing_target(tmp_path: Path) -> None:
    src = tmp_path / "cloud.bin"
    src.write_bytes(b"cloud")
    dst = tmp_path / "existing.bin"
    dst.write_bytes(b"keep-me")
    with pytest.raises(FileExistsError):
        cloud_save_restore_flow._atomic_copy_restore_file(str(src), str(dst), exclusive=True)
    assert dst.read_bytes() == b"keep-me"
    assert not list(tmp_path.glob("*.tmp"))


def test_keep_both_timestamp_is_utc() -> None:
    before = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    stamp = cloud_save_restore_flow._cloud_restore_utc_timestamp()
    after = time.strftime("%Y%m%d_%H%M%S", time.gmtime())
    assert re.fullmatch(r"\d{8}_\d{6}", stamp)
    assert before <= stamp <= after


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("", "overwrite"),
        (None, "overwrite"),
        ("   ", "overwrite"),
        ("overwrite", "overwrite"),
        ("OVERWRITE", "overwrite"),
        ("skip", "skip"),
        (" keep_both ", "keep_both"),
        ("keep-both", "keep_both"),
        ("keepboth", "keep_both"),
    ],
)
def test_normalize_conflict_policy(raw: Any, expected: str) -> None:
    assert cloud_save_restore_flow._normalize_cloud_restore_conflict_policy(raw) == expected


def test_invalid_conflict_policy_is_rejected_without_touching_files(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2"},
            local_files={"save.dat": b"local-1"},
        )
        plan = await _plan(service)
        with pytest.raises(TianyiApiError, match="冲突处理策略"):
            await _apply(service, plan["plan_id"], policy="destroy")
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert not list(target.rglob("*.cloud-*"))

        # 非法策略不应销毁计划：换合法别名仍可继续执行。
        result = await _apply(service, plan["plan_id"], policy="keep-both")
        assert result["status"] == "success", result
        assert result["conflict_policy"] == "keep_both"
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert list(target.glob("save.cloud-*.dat"))

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 5) 安全：路径越界 / 大小上限 / 临时文件
# ---------------------------------------------------------------------------


def test_plan_and_conflict_details_reject_path_escape(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        target = tmp_path / "DemoGame"
        target.mkdir()
        (target / "save.dat").write_bytes(b"local")
        extract = tmp_path / "extract"
        (extract / "Good").mkdir(parents=True)
        (extract / "Good" / "save.dat").write_bytes(b"cloud")
        escaped = tmp_path / "escaped.dat"
        escaped.write_bytes(b"cloud-escaped")

        entries = [
            {
                "entry_id": "good",
                "entry_name": "DemoGame",
                "archive_rel_path": "Good",
                "source_path": "",
            },
            {
                "entry_id": "escape",
                "entry_name": "escape",
                "archive_rel_path": "../escaped.dat",
                "source_path": "",
            },
        ]
        service = FakeRestoreService(
            tmp_path, entries=entries, extract_dir=extract, target_candidates=[str(target)]
        )
        plan = await _plan(service, selected_entry_ids=["good", "escape"])
        assert plan["accepted"] is True, plan
        assert plan["restorable_files"] == 1
        assert plan["conflict_count"] == 1
        assert len(plan["conflicts"]) == 1
        row = plan["conflicts"][0]
        _assert_conflict_row(row)
        assert row["rel_path"] == "save.dat"
        stored = service._cloud_save_restore_plan
        assert len(stored["copy_pairs"]) == 1
        src_file, dst_file = stored["copy_pairs"][0]
        assert os.path.normcase(src_file) == os.path.normcase(str(extract / "Good" / "save.dat"))
        assert os.path.normcase(dst_file) == os.path.normcase(str(target / "save.dat"))
        # 逃逸文件绝不能出现在复制计划/冲突明细里。
        assert all(
            os.path.normcase(str(escaped)) != os.path.normcase(str(dst))
            for _src, dst in stored["copy_pairs"]
        )

    asyncio.run(scenario())


def test_apply_rejects_destination_outside_plan_roots(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        target = tmp_path / "DemoGame"
        target.mkdir()
        src = tmp_path / "src.bin"
        src.write_bytes(b"cloud")
        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        victim = outside_dir / "victim.dat"
        victim.write_bytes(b"original")

        service = FakeRestoreService(
            tmp_path, entries=[], extract_dir=tmp_path / "extract"
        )
        service._cloud_save_restore_plan = {
            "plan_id": "plan-escape",
            "copy_pairs": [[str(src), str(victim)]],
            "copy_pair_meta": [{"rel_path": "../outside/victim.dat", "entry_id": "e1"}],
            "plan_items": [{"entry_id": "e1", "entry_name": "DemoGame", "file_count": 1}],
            "requires_confirmation": False,
            "target_dir": str(target),
            "entry_target_dirs": {},
            "game_id": "demo-1",
            "game_key": "demo",
            "game_title": "Demo Game",
            "version_name": "20260115_123456.7z",
            "selected_entry_ids": ["e1"],
            "manifest_playtime": {},
        }
        result = await _apply(service, "plan-escape")
        _assert_result_contract(result)
        assert result["status"] == "failed"
        assert result["reason"] == "apply_failed"
        assert "越界" in result["message"]
        assert result["restored_files"] == 0
        assert victim.read_bytes() == b"original"

    asyncio.run(scenario())


def test_size_limits_guard_restore_and_skip_bypasses_skipped_conflicts(
    tmp_path: Path, isolated_send_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cloud_save_restore_flow, "CLOUD_SAVE_RESTORE_MAX_FILE_BYTES", 4)
    monkeypatch.setattr(cloud_save_restore_flow, "CLOUD_SAVE_RESTORE_MAX_TOTAL_BYTES", 100)

    async def scenario() -> None:
        # 单文件超限：拒绝写入，目标目录保持原样。
        service, target, _extract = _prepare_restore(
            tmp_path / "single",
            cloud_files={"big.bin": b"12345"},
            local_files={},
        )
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"])
        _assert_result_contract(result)
        assert result["status"] == "failed"
        assert "上限" in result["message"]
        assert result["restored_files"] == 0
        assert not (target / "big.bin").exists()

        # skip 策略：本地已存在的大冲突文件被跳过，不因大小上限误伤。
        service2, target2, _extract2 = _prepare_restore(
            tmp_path / "skip",
            cloud_files={"big.bin": b"12345"},
            local_files={"big.bin": b"loc"},
        )
        plan2 = await _plan(service2)
        skipped = await _apply(service2, plan2["plan_id"], policy="skip")
        _assert_result_contract(skipped)
        assert skipped["status"] == "success", skipped
        assert skipped["skipped_conflicts_count"] == 1
        assert (target2 / "big.bin").read_bytes() == b"loc"

    asyncio.run(scenario())


def test_total_size_limit_aborts_restore(
    tmp_path: Path, isolated_send_dir: Path, monkeypatch
) -> None:
    monkeypatch.setattr(cloud_save_restore_flow, "CLOUD_SAVE_RESTORE_MAX_FILE_BYTES", 100)
    monkeypatch.setattr(cloud_save_restore_flow, "CLOUD_SAVE_RESTORE_MAX_TOTAL_BYTES", 5)

    async def scenario() -> None:
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"a.bin": b"123", "b.bin": b"456"},
            local_files={},
        )
        plan = await _plan(service)
        result = await _apply(service, plan["plan_id"])
        _assert_result_contract(result)
        assert result["status"] == "failed"
        assert "总体积" in result["message"]
        assert result["restored_files"] == 1
        assert len(list(target.glob("*.bin"))) == 1
        assert not list(target.rglob("*.tmp"))

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 6) RPC 契约：main.py（Decky RPC）与 tianyi_http.py（本地网页层）
# ---------------------------------------------------------------------------


def _load_plugin_main():
    """导入 main.py；Windows 测试环境缺少 pwd 时注入最小 stub（Linux 走真实 pwd）。"""
    try:
        import pwd  # noqa: F401
    except ImportError:
        fake_pwd = types.ModuleType("pwd")
        fake_pwd.getpwuid = lambda uid: types.SimpleNamespace(
            pw_uid=int(uid), pw_gid=int(uid), pw_name="deck", pw_dir=os.path.expanduser("~")
        )
        fake_pwd.getpwnam = lambda name: types.SimpleNamespace(
            pw_uid=1000, pw_gid=1000, pw_name=str(name), pw_dir=os.path.expanduser("~")
        )
        sys.modules.setdefault("pwd", fake_pwd)
    import main

    return main


def test_restore_rpc_signatures_expose_conflict_policy() -> None:
    service_sig = inspect.signature(TianyiService.apply_cloud_save_restore)
    assert "conflict_policy" in service_sig.parameters
    assert service_sig.parameters["conflict_policy"].default == "overwrite"
    main = _load_plugin_main()
    rpc_sig = inspect.signature(main.Plugin.apply_tianyi_cloud_save_restore)
    assert "conflict_policy" in rpc_sig.parameters
    assert callable(getattr(main.Plugin, "plan_tianyi_cloud_save_restore", None))
    assert callable(getattr(main.Plugin, "apply_tianyi_cloud_save_restore", None))


def test_plan_rpc_returns_conflicts_and_apply_rpc_forwards_policy(
    tmp_path: Path, isolated_send_dir: Path
) -> None:
    async def scenario() -> None:
        main = _load_plugin_main()
        service, target, _extract = _prepare_restore(
            tmp_path,
            cloud_files={"save.dat": b"cloud-version-2", "fresh.dat": b"cloud-fresh"},
            local_files={"save.dat": b"local-1"},
        )
        plugin = main.Plugin.__new__(main.Plugin)
        plugin.tianyi_service = service
        plan_payload = {
            "game_id": "demo-1",
            "game_key": "demo",
            "game_title": "Demo Game",
            "version_name": "20260115_123456.7z",
            "selected_entry_ids": [],
        }

        plan_response = await main.Plugin.plan_tianyi_cloud_save_restore(
            plugin, payload=plan_payload
        )
        assert plan_response["status"] == "success", plan_response
        plan = plan_response["data"]
        assert plan["accepted"] is True
        assert plan["conflict_count"] == 1
        assert plan["conflicts"][0]["rel_path"] == "save.dat"
        _assert_conflict_row(plan["conflicts"][0])

        # 新调用：skip 策略无需覆盖确认，不覆盖本地。
        apply_response = await main.Plugin.apply_tianyi_cloud_save_restore(
            plugin,
            payload={
                "plan_id": plan["plan_id"],
                "conflict_policy": "skip",
                "confirm_overwrite": False,
            },
        )
        assert apply_response["status"] == "success", apply_response
        applied = apply_response["data"]
        _assert_result_contract(applied)
        assert applied["status"] == "success"
        assert applied["conflict_policy"] == "skip"
        assert applied["skipped_conflicts_count"] == 1
        assert (target / "save.dat").read_bytes() == b"local-1"
        assert (target / "fresh.dat").read_bytes() == b"cloud-fresh"

        # 旧调用：不传 conflict_policy，confirm_overwrite=True 仍按覆盖执行并备份。
        plan2_response = await main.Plugin.plan_tianyi_cloud_save_restore(
            plugin, payload=plan_payload
        )
        plan2 = plan2_response["data"]
        assert plan2["accepted"] is True
        old_response = await main.Plugin.apply_tianyi_cloud_save_restore(
            plugin,
            payload={"plan_id": plan2["plan_id"], "confirm_overwrite": True},
        )
        assert old_response["status"] == "success"
        old_data = old_response["data"]
        _assert_result_contract(old_data)
        assert old_data["status"] == "success"
        assert old_data["conflict_policy"] == "overwrite"
        assert old_data["backed_up_files"] >= 1
        assert old_data["kept_both_count"] == 0
        assert (target / "save.dat").read_bytes() == b"cloud-version-2"

    asyncio.run(scenario())


def test_http_restore_handlers_forward_conflict_policy_and_conflicts() -> None:
    import tianyi_http

    class _FakeService:
        def __init__(self) -> None:
            self.calls: List[tuple] = []

        async def plan_cloud_save_restore(self, **kwargs):
            self.calls.append(("plan", kwargs))
            return {
                "accepted": True,
                "conflict_count": 1,
                "conflicts": [
                    {
                        "rel_path": "save.dat",
                        "local_size": 1,
                        "local_mtime": 10,
                        "cloud_size": 2,
                        "cloud_mtime": 20,
                        "local_exists": True,
                        "cloud_exists": True,
                    }
                ],
            }

        async def apply_cloud_save_restore(self, **kwargs):
            self.calls.append(("apply", kwargs))
            return {
                "status": "success",
                "conflict_policy": kwargs.get("conflict_policy"),
                "restored_files": 1,
                "skipped_conflicts": [],
                "skipped_conflicts_count": 0,
                "kept_both": [],
                "kept_both_count": 0,
            }

    class _FakeRequest:
        def __init__(self, payload: Dict[str, Any]) -> None:
            self._payload = payload

        async def json(self) -> Dict[str, Any]:
            return dict(self._payload)

    class _FakePlugin:
        def __init__(self, service: _FakeService) -> None:
            self.tianyi_service = service

    async def scenario() -> None:
        service = _FakeService()
        plugin = _FakePlugin(service)

        plan_response = await tianyi_http.handle_cloud_save_restore_plan(
            _FakeRequest(
                {
                    "game_id": "g1",
                    "game_key": "k1",
                    "game_title": "Demo",
                    "version_name": "v1",
                    "selected_entry_ids": ["e1"],
                }
            ),
            plugin,
        )
        plan_body = json.loads(plan_response.body)
        assert plan_body["status"] == "success"
        assert plan_body["data"]["conflicts"][0]["rel_path"] == "save.dat"
        assert service.calls[-1][0] == "plan"

        apply_response = await tianyi_http.handle_cloud_save_restore_apply(
            _FakeRequest(
                {
                    "plan_id": "p1",
                    "confirm_overwrite": False,
                    "conflict_policy": "keep_both",
                }
            ),
            plugin,
        )
        apply_body = json.loads(apply_response.body)
        assert apply_body["status"] == "success"
        assert apply_body["data"]["conflict_policy"] == "keep_both"
        assert service.calls[-1] == (
            "apply",
            {
                "plan_id": "p1",
                "confirm_overwrite": False,
                "conflict_policy": "keep_both",
            },
        )

        # 旧 HTTP 调用：缺省 conflict_policy → overwrite。
        default_response = await tianyi_http.handle_cloud_save_restore_apply(
            _FakeRequest({"plan_id": "p2", "confirm_overwrite": True}),
            plugin,
        )
        assert json.loads(default_response.body)["status"] == "success"
        assert service.calls[-1] == (
            "apply",
            {
                "plan_id": "p2",
                "confirm_overwrite": True,
                "conflict_policy": "overwrite",
            },
        )

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 7) 前端接线（源码级离线契约，配合 scripts/check-ui-scope.mjs 使用）
# ---------------------------------------------------------------------------


def test_frontend_conflict_modal_three_policies_and_result_counts_wiring() -> None:
    index_src = (REPO_ROOT / "src" / "index.tsx").read_text(encoding="utf-8")
    missing_src = (REPO_ROOT / "src" / "i18n.missing.ts").read_text(encoding="utf-8")
    i18n_src = (REPO_ROOT / "src" / "i18n.ts").read_text(encoding="utf-8")

    # 冲突详情弹窗：最多 N 条 + 总数，三个策略按钮。
    assert "function CloudSaveRestoreConflictModal(" in index_src
    assert "const CLOUD_RESTORE_CONFLICT_PREVIEW_LIMIT = 20;" in index_src
    assert "conflicts.slice(0, CLOUD_RESTORE_CONFLICT_PREVIEW_LIMIT)" in index_src
    assert "conflicts: modalConflicts" in index_src
    assert "total: conflictTotal" in index_src
    assert 'onChoose("overwrite")' in index_src
    assert 'onChoose("skip")' in index_src
    assert 'onChoose("keep_both")' in index_src
    assert 'children: "覆盖本地"' in index_src
    assert 'children: "跳过已有文件"' in index_src
    assert 'children: "保留两份"' in index_src
    assert "冲突文件（显示前 ${shown.length} 个，共 ${total} 个）" in index_src
    assert "…另有 ${remaining} 个冲突未显示" in index_src

    # 恢复 RPC 携带 conflict_policy；结果提示展示 恢复/跳过/保留两份 数量。
    assert "conflict_policy: policy" in index_src
    assert "恢复 ${restored} 个，跳过 ${skipped} 个，保留两份 ${keptBoth} 个" in index_src
    assert "skipped_conflicts_count" in index_src
    assert "kept_both_count" in index_src
    assert "最近一次：恢复 ${restoredCount} 个，跳过 ${skippedCount} 个，保留两份 ${keptCount} 个" in index_src
    assert "覆盖前已备份 ${backedUpCount} 个同名路径" in index_src

    # 中英词条与动态规则补齐，保证新增文案缺口为 0。
    for key in (
        "恢复冲突处理",
        "覆盖本地",
        "跳过已有文件",
        "保留两份",
        "本地",
        "云端",
        "本地缺失",
        "云端缺失",
        "最近一次",
        "用户已取消覆盖恢复",
        "覆盖本地：先备份本地文件，再写入云端存档。",
        "跳过已有文件：只恢复本地不存在的文件，已有文件保持不动。",
        "保留两份：本地文件保持不动，云端文件另存为同目录的 .cloud-时间戳 副本。",
    ):
        assert f'"{key}":' in missing_src, f"i18n.missing.ts 缺少词条：{key}"
    assert "个本地文件与云端版本冲突" in i18n_src
    assert "个冲突未显示" in i18n_src
    assert "保留两份" in i18n_src
