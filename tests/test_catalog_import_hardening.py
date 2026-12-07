"""P2-6 目录 CSV 导入/回滚硬化（离线单测）。

覆盖：
- 备份份数有上限（含 before-rollback 快照），不会无限增长；
- 拒绝“导入源就是当前目录文件”（含符号链接/硬链接指向同一文件）；
- 拒绝损坏 CSV，且失败不改变当前目录；
- 符号链接安全：不跟随符号链接写备份、回滚忽略符号链接备份；
- 备份“最新”按文件名时间戳判定，不受 mtime 被 copy 元数据带偏影响；
- 重载失败时自动恢复旧目录，保证“导入/回滚失败不破坏当前清单”。
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from pathlib import Path

import pytest

import catalog_flow
from tianyi_service import TianyiService
from tianyi_store import TianyiStateStore

HEADER = (
    "game_id,title,category_parent,categories,down_url,pwd,openpath,filesize_z,"
    "list_filesize,platform,cover_url,cover_portrait_url,steam_appid"
)
KEEP = catalog_flow.CATALOG_BACKUP_KEEP

IMPORT_KEYS = {
    "ok",
    "updated",
    "dry_run",
    "rows",
    "sha256",
    "source",
    "target",
    "backup",
    "added_count",
    "added",
    "message",
}
DRY_RUN_KEYS = {
    "ok",
    "dry_run",
    "rows",
    "sha256",
    "source",
    "target",
    "backup",
    "message",
}
ROLLBACK_KEYS = {"ok", "rolled_back", "rows", "sha256", "backup", "target", "message"}


def _csv(rows: int = 15, *, tag: str = "Game") -> bytes:
    lines = [HEADER]
    for index in range(1, rows + 1):
        lines.append(
            f"{index},{tag} {index},5,Action,https://cloud.189.cn/t/code{index},,"
            f"{tag} {index}/Game.7z,100,100 B,pc,,,0"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


class _Catalog:
    def __init__(self) -> None:
        self.csv_path = ""
        self.json_path = ""
        self.entries: list[object] = []
        self.source = "csv"
        self.load_calls = 0
        self.fail_load_times = 0

    def load(self) -> None:
        self.load_calls += 1
        if self.fail_load_times > 0:
            self.fail_load_times -= 1
            raise RuntimeError("模拟目录重载失败")
        self.entries = [1, 2, 3]


def _service(tmp_path: Path):
    state_dir = tmp_path / "state" / "tianyi"
    state_dir.mkdir(parents=True)
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(state_dir / "state.json"))
    service.catalog = _Catalog()
    service._invalidate_panel_cache = lambda **kwargs: None
    service._catalog_update_notice = {}
    return service, state_dir


def _require_symlink_support(target: Path, link: Path) -> None:
    try:
        os.symlink(str(target), str(link))
    except (OSError, NotImplementedError) as exc:  # Windows 无权限时跳过而不是失败
        pytest.skip(f"当前平台不支持创建符号链接: {exc}")


def _backups(state_dir: Path, pattern: str = "catalog.csv.bak-*") -> list[Path]:
    return sorted(state_dir.glob(pattern))


def _write_meta_sentinel(state_dir: Path) -> Path:
    meta = state_dir / "catalog.csv.meta.json"
    meta.write_text('{"marker": "old"}', encoding="utf-8")
    return meta


# ---------------------------------------------------------------------------
# 返回键契约：保持既有 API
# ---------------------------------------------------------------------------


def test_return_keys_unchanged(tmp_path):
    service, state_dir = _service(tmp_path)
    source = tmp_path / "catalog.csv"
    source.write_bytes(_csv())
    dry = asyncio.run(service.import_catalog_csv(str(source), dry_run=True))
    assert set(dry) == DRY_RUN_KEYS

    full = asyncio.run(service.import_catalog_csv(str(source)))
    assert set(full) == IMPORT_KEYS
    # 再导入一次以产生备份，然后检查回滚返回键。
    again = asyncio.run(service.import_catalog_csv(str(source)))
    assert Path(again["backup"]).is_file()
    assert (state_dir / "catalog.csv").is_file()
    rolled = asyncio.run(service.rollback_catalog())
    assert set(rolled) == ROLLBACK_KEYS


# ---------------------------------------------------------------------------
# 源 = 目标 拒绝
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dry_run", [False, True])
def test_import_rejects_source_equal_target(tmp_path, dry_run):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    meta = _write_meta_sentinel(state_dir)

    with pytest.raises(ValueError, match="相同"):
        asyncio.run(service.import_catalog_csv(str(target), dry_run=dry_run))

    assert target.read_bytes() == current
    assert meta.read_text("utf-8") == '{"marker": "old"}'
    assert _backups(state_dir) == []


def test_import_rejects_source_symlinked_to_target(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    alias = tmp_path / "alias.csv"
    _require_symlink_support(target, alias)

    with pytest.raises(ValueError, match="相同"):
        asyncio.run(service.import_catalog_csv(str(alias)))

    assert target.read_bytes() == current
    assert _backups(state_dir) == []


def test_import_rejects_source_hardlinked_to_target(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    alias = tmp_path / "alias.csv"
    try:
        os.link(target, alias)
    except (OSError, NotImplementedError) as exc:
        pytest.skip(f"当前文件系统不支持硬链接: {exc}")

    with pytest.raises(ValueError, match="相同"):
        asyncio.run(service.import_catalog_csv(str(alias)))

    assert target.read_bytes() == current
    assert _backups(state_dir) == []


# ---------------------------------------------------------------------------
# 损坏/非法 CSV 拒绝，且当前目录保持不变
# ---------------------------------------------------------------------------

_CORRUPT_CASES = [
    pytest.param(b"", "为空", id="empty-file"),
    pytest.param(b"\x00\x01\x02\x03binary", "NUL", id="nul-bytes"),
    pytest.param(b"game_id,title\n\xff\xfe\n", "UTF-8", id="invalid-utf8"),
    pytest.param(HEADER.encode("utf-8") + b"\n", "有效条目过少", id="no-rows"),
    pytest.param(_csv(rows=3), "有效条目过少", id="too-few-rows"),
    pytest.param(
        HEADER.encode("utf-8")
        + b"\n1,"
        + b"A" * 200000
        + b",5,Action,https://cloud.189.cn/t/c1,,G/G.7z,100,100 B,pc,,,0\n",
        "解析失败",
        id="oversized-field",
    ),
]


@pytest.mark.parametrize(("payload", "match"), _CORRUPT_CASES)
def test_corrupt_csv_rejected_and_current_catalog_kept(tmp_path, payload, match):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    meta = _write_meta_sentinel(state_dir)
    source = tmp_path / "broken.csv"
    source.write_bytes(payload)

    with pytest.raises(ValueError, match=match):
        asyncio.run(service.import_catalog_csv(str(source)))

    assert target.read_bytes() == current
    assert meta.read_text("utf-8") == '{"marker": "old"}'
    assert _backups(state_dir) == []


def test_duplicate_game_id_rejected_and_current_catalog_kept(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    meta = _write_meta_sentinel(state_dir)
    lines = [HEADER]
    for index in range(1, 16):
        lines.append(
            f"7,Game,5,Action,https://cloud.189.cn/t/c{index},,G/G.7z,1,1 B,pc,,,0"
        )
    source = tmp_path / "duplicate.csv"
    source.write_text("\n".join(lines) + "\n", encoding="utf-8")

    with pytest.raises(ValueError, match="game_id 重复"):
        asyncio.run(service.import_catalog_csv(str(source)))

    assert target.read_bytes() == current
    assert meta.read_text("utf-8") == '{"marker": "old"}'
    assert _backups(state_dir) == []


# ---------------------------------------------------------------------------
# 备份份数上限 / 最新备份选择
# ---------------------------------------------------------------------------


def test_imports_prune_old_backups_but_keep_latest_rollback(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="v0"))
    for index in range(1, 12):
        source = tmp_path / f"v{index}.csv"
        source.write_bytes(_csv(tag=f"v{index}"))
        asyncio.run(service.import_catalog_csv(str(source)))

    backups = _backups(state_dir)
    assert len(backups) == KEEP, "备份份数应有上限"
    assert target.read_bytes() == _csv(tag="v11")

    # 最新备份里应是“上一次导入前”的内容。
    rolled = asyncio.run(service.rollback_catalog())
    assert rolled["rolled_back"] is True
    assert target.read_bytes() == _csv(tag="v10")


def test_rollback_prunes_before_rollback_snapshots(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="v0"))
    source = tmp_path / "v1.csv"
    source.write_bytes(_csv(tag="v1"))
    asyncio.run(service.import_catalog_csv(str(source)))

    for _ in range(KEEP + 3):
        asyncio.run(service.rollback_catalog())

    snapshots = _backups(state_dir, "catalog.csv.before-rollback-*")
    assert 1 <= len(snapshots) <= KEEP
    assert target.read_bytes() == _csv(tag="v0")


def test_rollback_picks_latest_by_name_not_mtime(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="current"))
    older = state_dir / "catalog.csv.bak-20260101-000000"
    older.write_bytes(_csv(tag="OldStamp"))
    newest = state_dir / "catalog.csv.bak-20261207-120000"
    newest.write_bytes(_csv(tag="NewStamp"))
    legacy = state_dir / "catalog.csv.bak-legacy"
    legacy.write_bytes(_csv(tag="Legacy"))
    now = time.time()
    # 故意让 mtime 顺序与文件名时间戳相反：修复前会选错备份。
    os.utime(older, (now + 5000, now + 5000))
    os.utime(newest, (now - 5000, now - 5000))
    os.utime(legacy, (now + 9000, now + 9000))

    result = asyncio.run(service.rollback_catalog())

    assert Path(result["backup"]).name == "catalog.csv.bak-20261207-120000"
    assert target.read_bytes() == _csv(tag="NewStamp")


def test_rollback_orders_same_second_backups_by_sequence(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="current"))
    base = state_dir / "catalog.csv.bak-20261207-120000"
    base.write_bytes(_csv(tag="base"))
    second = state_dir / "catalog.csv.bak-20261207-120000-1"
    second.write_bytes(_csv(tag="second"))
    third = state_dir / "catalog.csv.bak-20261207-120000-2"
    third.write_bytes(_csv(tag="third"))
    now = time.time()
    os.utime(base, (now + 20, now + 20))  # 同一秒内序号更大者才是更新的
    os.utime(second, (now + 10, now + 10))
    os.utime(third, (now, now))

    result = asyncio.run(service.rollback_catalog())

    assert Path(result["backup"]).name == "catalog.csv.bak-20261207-120000-2"
    assert target.read_bytes() == _csv(tag="third")


def test_backup_sequence_stays_monotonic_after_pruning(tmp_path, monkeypatch):
    """同一秒内序号必须单调递增：旧备份被清理后不能复用更小序号，否则回滚会选错。"""
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="v0"))
    stamp = "20261207-120000"
    monkeypatch.setattr(catalog_flow, "_catalog_backup_stamp", lambda: stamp)

    total = KEEP + 4
    for index in range(1, total + 1):
        source = tmp_path / f"v{index}.csv"
        source.write_bytes(_csv(tag=f"v{index}"))
        asyncio.run(service.import_catalog_csv(str(source)))

    names = sorted(path.name for path in _backups(state_dir))
    assert len(names) == KEEP
    assert names[-1] == f"catalog.csv.bak-{stamp}-{total - 1}"

    rolled = asyncio.run(service.rollback_catalog())
    assert Path(rolled["backup"]).name == names[-1]
    assert target.read_bytes() == _csv(tag=f"v{total - 1}")


def test_prune_helper_keeps_newest_and_skips_symlinks(tmp_path):
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    for index in range(KEEP + 3):
        (state_dir / f"catalog.csv.before-rollback-2026010{index}-000000").write_bytes(b"x")
    unrelated = tmp_path / "unrelated.bin"
    unrelated.write_bytes(b"keep")
    linked = state_dir / "catalog.csv.before-rollback-20990101-000000"
    _require_symlink_support(unrelated, linked)

    catalog_flow._prune_catalog_backups(str(state_dir), "catalog.csv")

    remaining = sorted(state_dir.glob("catalog.csv.before-rollback-*"))
    regular = [path for path in remaining if not path.is_symlink()]
    assert len(regular) == KEEP
    assert linked.is_symlink(), "符号链接备份不参与清理"
    assert unrelated.read_bytes() == b"keep"


# ---------------------------------------------------------------------------
# 符号链接安全
# ---------------------------------------------------------------------------


def test_import_replaces_symlinked_target_without_following_it(tmp_path):
    service, state_dir = _service(tmp_path)
    unrelated = tmp_path / "unrelated.bin"
    unrelated_bytes = b"do not touch"
    unrelated.write_bytes(unrelated_bytes)
    target = state_dir / "catalog.csv"
    _require_symlink_support(unrelated, target)
    incoming = _csv(tag="Incoming")
    source = tmp_path / "incoming.csv"
    source.write_bytes(incoming)

    result = asyncio.run(service.import_catalog_csv(str(source)))

    assert unrelated.read_bytes() == unrelated_bytes, "不应顺着符号链接改写无关文件"
    assert not target.is_symlink()
    assert target.read_bytes() == incoming
    assert result["backup"] == ""  # 符号链接目标不当作旧清单备份
    assert _backups(state_dir) == []


def test_import_does_not_write_through_precreated_backup_symlink(tmp_path, monkeypatch):
    service, state_dir = _service(tmp_path)
    unrelated = tmp_path / "unrelated.bin"
    unrelated_bytes = b"do not touch"
    unrelated.write_bytes(unrelated_bytes)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    stamp = "20261207-120000"
    monkeypatch.setattr(catalog_flow, "_catalog_backup_stamp", lambda: stamp)
    hijack = state_dir / f"catalog.csv.bak-{stamp}"
    _require_symlink_support(unrelated, hijack)
    incoming = _csv(tag="Incoming")
    source = tmp_path / "incoming.csv"
    source.write_bytes(incoming)

    result = asyncio.run(service.import_catalog_csv(str(source)))

    assert unrelated.read_bytes() == unrelated_bytes, "不应顺着预置备份符号链接写无关文件"
    backup = Path(result["backup"])
    assert backup.name == f"catalog.csv.bak-{stamp}-1"
    assert backup.read_bytes() == current
    # 回滚时忽略符号链接备份，仍选中真正的普通备份文件。
    rolled = asyncio.run(service.rollback_catalog())
    assert Path(rolled["backup"]).name == f"catalog.csv.bak-{stamp}-1"
    assert target.read_bytes() == current
    assert unrelated.read_bytes() == unrelated_bytes


def test_import_does_not_write_through_precreated_meta_tmp_symlink(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="Current"))
    unrelated = tmp_path / "unrelated.bin"
    unrelated_bytes = b"do not touch"
    unrelated.write_bytes(unrelated_bytes)
    hijack = state_dir / "catalog.csv.meta.json.tmp"
    _require_symlink_support(unrelated, hijack)
    source = tmp_path / "incoming.csv"
    source.write_bytes(_csv(tag="Incoming"))

    asyncio.run(service.import_catalog_csv(str(source)))

    assert unrelated.read_bytes() == unrelated_bytes, "元数据写入不应顺着临时文件名符号链接"
    assert hijack.is_symlink()
    assert (state_dir / "catalog.csv.meta.json").is_file()


def test_atomic_write_failure_keeps_current_catalog(tmp_path, monkeypatch):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    service.catalog.csv_path = str(target)
    meta = _write_meta_sentinel(state_dir)
    source = tmp_path / "incoming.csv"
    source.write_bytes(_csv(tag="Incoming"))

    def _boom(*args, **kwargs):
        raise OSError("模拟原子写失败")

    monkeypatch.setattr(catalog_flow, "_atomic_write_file", _boom)

    with pytest.raises(OSError, match="模拟原子写失败"):
        asyncio.run(service.import_catalog_csv(str(source)))

    assert target.read_bytes() == current
    assert service.catalog.csv_path == str(target)
    assert meta.read_text("utf-8") == '{"marker": "old"}'
    # 备份在写失败前已建立，但当前目录内容未被破坏。
    backups = _backups(state_dir)
    assert len(backups) == 1
    assert backups[0].read_bytes() == current


def test_rollback_ignores_symlinked_backup(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="Current"))
    unrelated = tmp_path / "unrelated.csv"
    unrelated_bytes = _csv(tag="Unrelated")
    unrelated.write_bytes(unrelated_bytes)
    real_backup = state_dir / "catalog.csv.bak-20260101-000000"
    real_backup.write_bytes(_csv(tag="RealBackup"))
    link_backup = state_dir / "catalog.csv.bak-20261207-235959"
    _require_symlink_support(unrelated, link_backup)

    result = asyncio.run(service.rollback_catalog())

    assert Path(result["backup"]).name == "catalog.csv.bak-20260101-000000"
    assert target.read_bytes() == _csv(tag="RealBackup")
    assert unrelated.read_bytes() == unrelated_bytes

    # 只剩符号链接备份时视为“没有可回滚的备份”，当前目录保持不动。
    real_backup.unlink()
    current = target.read_bytes()
    with pytest.raises(ValueError, match="没有可回滚"):
        asyncio.run(service.rollback_catalog())
    assert target.read_bytes() == current
    assert unrelated.read_bytes() == unrelated_bytes


# ---------------------------------------------------------------------------
# 原子性：失败不破坏当前目录
# ---------------------------------------------------------------------------


def test_failed_reload_after_import_restores_current_catalog(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    service.catalog.csv_path = str(target)
    meta = _write_meta_sentinel(state_dir)
    source = tmp_path / "incoming.csv"
    source.write_bytes(_csv(tag="Incoming"))
    service.catalog.fail_load_times = 1

    with pytest.raises(RuntimeError, match="模拟目录重载失败"):
        asyncio.run(service.import_catalog_csv(str(source)))

    assert target.read_bytes() == current, "导入失败应恢复旧目录文件"
    assert service.catalog.csv_path == str(target)
    assert service.catalog.entries == [1, 2, 3], "失败后应重新加载旧目录"
    assert meta.read_text("utf-8") == '{"marker": "old"}', "失败时不应写入新元数据"
    assert list(state_dir.glob(".catalog_import_*")) == []
    assert list(state_dir.glob(".catalog_restore_*")) == []


def test_failed_rollback_reload_restores_current_catalog(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    service.catalog.csv_path = str(target)
    meta = _write_meta_sentinel(state_dir)
    (state_dir / "catalog.csv.bak-20260101-000000").write_bytes(_csv(tag="Older"))
    service.catalog.fail_load_times = 1

    with pytest.raises(RuntimeError, match="模拟目录重载失败"):
        asyncio.run(service.rollback_catalog())

    assert target.read_bytes() == current, "回滚失败应恢复当前目录文件"
    assert service.catalog.csv_path == str(target)
    assert service.catalog.entries == [1, 2, 3]
    assert meta.read_text("utf-8") == '{"marker": "old"}'


def test_backup_failure_keeps_current_catalog(tmp_path, monkeypatch):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    current = _csv(tag="Current")
    target.write_bytes(current)
    source = tmp_path / "incoming.csv"
    source.write_bytes(_csv(tag="Incoming"))

    def _boom(*args, **kwargs):
        raise OSError("模拟备份失败")

    monkeypatch.setattr(catalog_flow, "_write_catalog_backup", _boom)

    with pytest.raises(ValueError, match="备份旧目录失败"):
        asyncio.run(service.import_catalog_csv(str(source)))

    assert target.read_bytes() == current
    assert _backups(state_dir) == []


def test_prune_keeps_manual_non_canonical_bak_files(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv(tag="Current"))
    for index in range(KEEP + 3):
        (state_dir / f"catalog.csv.bak-2026010{index}-000000").write_bytes(_csv(tag=f"b{index}"))
    manual = state_dir / "catalog.csv.bak-manual"
    manual.write_bytes(_csv(tag="Manual"))
    source = tmp_path / "incoming.csv"
    source.write_bytes(_csv(tag="Incoming"))

    asyncio.run(service.import_catalog_csv(str(source)))

    canonical = [
        path
        for path in state_dir.glob("catalog.csv.bak-*")
        if re.search(r"bak-\d{8}-\d{6}", path.name)
    ]
    assert len(canonical) == KEEP
    assert manual.is_file(), "不是本模块创建的 .bak-* 文件不应被清理"
    assert manual.read_bytes() == _csv(tag="Manual")
