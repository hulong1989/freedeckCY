"""P2-6: manual catalog CSV import with validation, backup and atomic replace."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from tianyi_service import TianyiService
from tianyi_store import TianyiStateStore

HEADER = (
    "game_id,title,category_parent,categories,down_url,pwd,openpath,filesize_z,"
    "list_filesize,platform,cover_url,cover_portrait_url,steam_appid"
)


def _csv(rows: int = 15, *, url: str = "https://cloud.189.cn/t/code{index}") -> bytes:
    lines = [HEADER]
    for index in range(1, rows + 1):
        lines.append(
            f"{index},Game {index},5,Action,{url.format(index=index)},,Game {index}/Game.7z,"
            "100,100 B,pc,,,0"
        )
    return ("\n".join(lines) + "\n").encode("utf-8")


def _service(tmp_path: Path):
    state_dir = tmp_path / "state" / "tianyi"
    state_dir.mkdir(parents=True)
    service = TianyiService.__new__(TianyiService)
    service.store = TianyiStateStore(str(state_dir / "state.json"))

    class _Catalog:
        csv_path = ""
        json_path = ""
        entries: list[object] = []
        source = "csv"

        def load(self):
            type(self).entries = [1, 2, 3]

    service.catalog = _Catalog()
    service._invalidate_panel_cache = lambda **kwargs: None
    service._catalog_update_notice = {}
    return service, state_dir


def test_import_dry_run_does_not_write(tmp_path):
    service, state_dir = _service(tmp_path)
    source = tmp_path / "catalog.csv"
    source.write_bytes(_csv())
    result = asyncio.run(service.import_catalog_csv(str(source), dry_run=True))
    assert result["dry_run"] is True and result["rows"] == 15
    assert not (state_dir / "catalog.csv").exists()


def test_import_writes_atomically_and_reloads(tmp_path):
    service, state_dir = _service(tmp_path)
    source = tmp_path / "catalog.csv"
    source.write_bytes(_csv())
    result = asyncio.run(service.import_catalog_csv(str(source)))
    target = state_dir / "catalog.csv"
    assert result["updated"] is True
    assert target.read_bytes() == source.read_bytes()
    assert service.catalog.csv_path == str(target)
    assert (state_dir / "catalog.csv.meta.json").is_file()


def test_import_creates_backup_of_previous_catalog(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(b"old,catalog\n")
    source = tmp_path / "catalog.csv"
    source.write_bytes(_csv())
    result = asyncio.run(service.import_catalog_csv(str(source)))
    backup = Path(result["backup"])
    assert backup.is_file()
    assert backup.read_bytes() == b"old,catalog\n"
    assert backup.name.startswith("catalog.csv.bak-")


def test_import_rejects_duplicate_game_id(tmp_path):
    service, state_dir = _service(tmp_path)
    lines = HEADER + "\n" + "\n".join(
        [f"1,Game {i},5,Action,https://cloud.189.cn/t/c{i},,G{i}/G.7z,1,1 B,pc,,,0" for i in range(15)]
    )
    source = tmp_path / "catalog.csv"
    source.write_text(lines + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="game_id 重复"):
        asyncio.run(service.import_catalog_csv(str(source)))
    assert not (state_dir / "catalog.csv").exists()


def test_import_rejects_untrusted_url_domain(tmp_path):
    service, _state_dir = _service(tmp_path)
    source = tmp_path / "catalog.csv"
    source.write_bytes(_csv(url="https://evil.example/t/{index}"))
    with pytest.raises(ValueError, match="域名不受支持"):
        asyncio.run(service.import_catalog_csv(str(source)))


def test_import_rejects_missing_file_or_bad_header(tmp_path):
    service, _state_dir = _service(tmp_path)
    with pytest.raises(ValueError, match="不存在"):
        asyncio.run(service.import_catalog_csv(str(tmp_path / "missing.csv")))
    source = tmp_path / "bad.csv"
    source.write_bytes(b"game_id,title\n1,broken\n")
    with pytest.raises(ValueError, match="缺少字段"):
        asyncio.run(service.import_catalog_csv(str(source)))


def test_rollback_restores_latest_backup(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    old = _csv()
    target.write_bytes(old)
    new = _csv().replace(b"Game", b"Updated")
    source = tmp_path / "new.csv"
    source.write_bytes(new)
    asyncio.run(service.import_catalog_csv(str(source)))
    assert target.read_bytes() == new
    result = asyncio.run(service.rollback_catalog())
    assert result["rolled_back"] is True
    assert target.read_bytes() == old
    assert result["rows"] == 15


def test_rollback_without_backup_errors(tmp_path):
    service, _state_dir = _service(tmp_path)
    with pytest.raises(ValueError, match="没有可回滚"):
        asyncio.run(service.rollback_catalog())


def test_rollback_rejects_invalid_backup(tmp_path):
    service, state_dir = _service(tmp_path)
    target = state_dir / "catalog.csv"
    target.write_bytes(_csv())
    bad_backup = state_dir / "catalog.csv.bak-20260101-000000"
    bad_backup.write_bytes(b"game_id,title\n1,broken\n")
    with pytest.raises(ValueError, match="备份无效"):
        asyncio.run(service.rollback_catalog())
    assert target.read_bytes() == _csv()
