"""内置离线目录种子兜底。"""

import asyncio
import csv
import gzip
from pathlib import Path

import catalog_flow

SEED = Path(__file__).resolve().parent.parent / "defaults" / "tianyi_catalog" / "catalog-seed.csv.gz"


class _Catalog:
    entries = []

    def load(self):
        path = Path(self.csv_path)
        if not path.is_file():
            self.entries = []
            return
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            self.entries = list(csv.DictReader(handle))


class _Store:
    def __init__(self, state_file):
        self.state_file = str(state_file)


def test_seed_file_is_valid_gzip_csv():
    assert SEED.is_file()
    data = gzip.decompress(SEED.read_bytes())
    rows = list(csv.DictReader(data.decode("utf-8-sig").splitlines()))
    assert len(rows) > 1000
    assert rows[0].get("game_id")


def test_restore_seed_when_catalog_empty(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_DISABLE_CATALOG_SEED", raising=False)
    catalog = _Catalog()
    # 模拟首次启动：本地还没有目录文件，GameCatalog.csv_path 为空。
    catalog.csv_path = ""
    service = object.__new__(catalog_flow.CatalogFlowMixin)
    service.catalog = catalog
    service.store = _Store(tmp_path / "tianyi" / "state.json")
    assert asyncio.run(service.restore_bundled_catalog_seed()) is True
    assert catalog.entries
    assert catalog.csv_path
    assert Path(catalog.csv_path).is_file()


def test_restore_seed_skips_when_catalog_loaded(tmp_path, monkeypatch):
    monkeypatch.delenv("FREEDECKCY_DISABLE_CATALOG_SEED", raising=False)
    catalog = _Catalog()
    catalog.entries = [{"game_id": "1"}]
    catalog.csv_path = str(tmp_path / "tianyi" / "catalog.csv")
    service = object.__new__(catalog_flow.CatalogFlowMixin)
    service.catalog = catalog
    service.store = _Store(tmp_path / "tianyi" / "state.json")
    assert asyncio.run(service.restore_bundled_catalog_seed()) is False
    assert not Path(catalog.csv_path).exists()
