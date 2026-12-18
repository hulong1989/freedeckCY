"""Store 扁平布局（defaults 内容在插件根）的路径回退测试。

Decky Store 的源码构建（Decky CLI 0.0.7）会把 `defaults/` 内容铺平到插件根，
而 GitHub Release zip 保留 `defaults/`。这里在 tmp 里构造「只有根、没有 defaults/」
的模拟插件目录，验证各资源查找都优先 defaults、并能在 Store 布局下回退成功。
"""

from __future__ import annotations

import asyncio
import csv
import gzip
import platform
import shutil
from pathlib import Path

import pytest

import aria2_manager
import catalog_flow
import config
import decky
import diagnostics_flow
import game_catalog
import save_manifest
import seven_zip_manager
import store_paths
import tianyi_client
import tianyi_http


REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_SEED = REPO_ROOT / "defaults" / "tianyi_catalog" / "catalog-seed.csv.gz"


def _arch() -> str:
    """与 aria2_manager/seven_zip_manager 相同的平台 → 运行时目录名归一。"""
    machine = str(platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return machine


@pytest.fixture
def flat_store(tmp_path: Path) -> Path:
    """模拟 Store 构建后的插件根：defaults 的内容全在根，没有 defaults/ 目录。"""
    root = tmp_path / "store-plugin"
    arch = _arch()
    files = {
        f"runtime/aria2/{arch}/aria2c": b"#!/bin/sh\necho aria2\n",
        f"runtime/7z/{arch}/7zz": b"#!/bin/sh\necho 7z\n",
        f"runtime/node/{arch}/bin/node": b"#!/bin/sh\necho node\n",
        "ludusavi/manifest.json.gz": gzip.compress(b'{"games":{}}'),
        "tianyi_library_ui/index.html": "<html>store layout</html>\n",
        "tianyi_catalog/catalog-seed.csv.gz": gzip.compress(b"game_id,title\n1,x\n"),
        "tianyi_catalog/freedeckcy_catalog.csv": "game_id,title,down_url,openpath\n1,x,https://example.com/x,\n",
        "tianyi_catalog/cover_index.csv": "game_id,cover_url\n1,https://example.com/x.jpg\n",
    }
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content if isinstance(content, bytes) else content.encode("utf-8"))
    for rel in (
        f"runtime/aria2/{arch}/aria2c",
        f"runtime/7z/{arch}/7zz",
        f"runtime/node/{arch}/bin/node",
    ):
        (root / rel).chmod(0o755)
    assert not (root / "defaults").exists(), "fixture 必须模拟 store 扁平布局：不能有 defaults/ 目录"
    return root


def test_defaults_candidates_order_and_resolution(tmp_path: Path) -> None:
    """defaults/ 优先，root 回退；都没有时返回 defaults 路径供报错/诊断。"""
    root = tmp_path / "plugin"
    candidates = store_paths.defaults_candidates(root, "ludusavi", "manifest.json.gz")
    assert candidates == [root / "defaults" / "ludusavi" / "manifest.json.gz", root / "ludusavi" / "manifest.json.gz"]
    assert store_paths.resolve_defaults_path(root, "ludusavi", "manifest.json.gz") == candidates[0]

    flat = candidates[1]
    flat.parent.mkdir(parents=True)
    flat.write_bytes(b"flat")
    assert store_paths.resolve_defaults_path(root, "ludusavi", "manifest.json.gz") == flat

    legacy = candidates[0]
    legacy.parent.mkdir(parents=True)
    legacy.write_bytes(b"legacy")
    assert store_paths.resolve_defaults_path(root, "ludusavi", "manifest.json.gz") == legacy


def test_runtime_managers_find_flattened_binaries(flat_store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    arch = _arch()
    for name in ("FREEDECKCY_ARIA2_BIN", "FRIENDECK_ARIA2_BIN", "FREEDECKCY_7Z_BIN"):
        monkeypatch.delenv(name, raising=False)

    aria2 = aria2_manager.Aria2Manager(str(flat_store), str(tmp_path / "work"))
    assert Path(aria2._resolve_binary_path()) == flat_store / "runtime" / "aria2" / arch / "aria2c"

    seven = seven_zip_manager.SevenZipManager(str(flat_store))
    assert Path(seven._resolve_binary_path()) == flat_store / "runtime" / "7z" / arch / "7zz"

    # 两种布局同时存在时仍优先 defaults/（GitHub Release / 本地开发布局不变）。
    for rel in (f"defaults/runtime/aria2/{arch}/aria2c", f"defaults/runtime/7z/{arch}/7zz"):
        path = flat_store / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"legacy")
    assert Path(aria2._resolve_binary_path()) == flat_store / "defaults" / "runtime" / "aria2" / arch / "aria2c"
    assert Path(seven._resolve_binary_path()) == flat_store / "defaults" / "runtime" / "7z" / arch / "7zz"


def test_manifest_and_library_ui_fall_back_to_flattened(flat_store: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FREEDECKCY_LUDUSAVI_MANIFEST", raising=False)
    assert save_manifest.manifest_path(str(flat_store)) == str(flat_store / "ludusavi" / "manifest.json.gz")

    monkeypatch.setattr(decky, "DECKY_PLUGIN_DIR", str(flat_store))
    assert tianyi_http._ui_root() == (flat_store / "tianyi_library_ui").resolve()

    # defaults/ 存在时优先。
    legacy_manifest = flat_store / "defaults" / "ludusavi" / "manifest.json.gz"
    legacy_manifest.parent.mkdir(parents=True)
    legacy_manifest.write_bytes(b"legacy")
    assert save_manifest.manifest_path(str(flat_store)) == str(legacy_manifest)

    legacy_ui = flat_store / "defaults" / "tianyi_library_ui" / "index.html"
    legacy_ui.parent.mkdir(parents=True)
    legacy_ui.write_text("<html>legacy</html>", encoding="utf-8")
    assert tianyi_http._ui_root() == (flat_store / "defaults" / "tianyi_library_ui").resolve()


def test_game_catalog_paths_fall_back_to_flattened(
    flat_store: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in (
        "FREEDECKCY_GAME_CATALOG_CSV",
        "FRIENDECK_GAME_CATALOG_CSV",
        "FREEDECKCY_COVER_INDEX_CSV",
        "FRIENDECK_COVER_INDEX_CSV",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(decky, "DECKY_PLUGIN_DIR", str(flat_store))
    monkeypatch.setattr(config, "DECKY_SEND_DIR", str(tmp_path / "send"))
    empty_cwd = tmp_path / "cwd"
    empty_cwd.mkdir()
    monkeypatch.chdir(empty_cwd)

    assert game_catalog.resolve_default_catalog_path() == str(
        (flat_store / "tianyi_catalog" / "freedeckcy_catalog.csv").resolve()
    )
    assert game_catalog.resolve_default_cover_index_path() == str(
        (flat_store / "tianyi_catalog" / "cover_index.csv").resolve()
    )


def test_node_resolution_falls_back_to_flattened_runtime(
    flat_store: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    arch = _arch()
    expected = flat_store / "runtime" / "node" / arch / "bin" / "node"
    monkeypatch.setenv("DECKY_PLUGIN_DIR", str(flat_store))
    monkeypatch.delenv("FREEDECKCY_NODE_BIN", raising=False)

    assert tianyi_client._resolve_node_binary() == str(expected)
    assert diagnostics_flow._find_cloud_node_binary(str(flat_store), arch) == str(expected)


class _SeedCatalog:
    entries: list = []

    def load(self) -> None:
        path = Path(self.csv_path)
        if not path.is_file():
            self.entries = []
            return
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            self.entries = list(csv.DictReader(handle))


class _SeedStore:
    def __init__(self, state_file: Path) -> None:
        self.state_file = str(state_file)


def test_catalog_seed_restores_from_flattened_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """模拟 store zip 的扁平种子：seed 位于 <root>/tianyi_catalog/，没有 defaults/。"""
    store_root = tmp_path / "store-plugin"
    flat_seed = store_root / "tianyi_catalog" / "catalog-seed.csv.gz"
    flat_seed.parent.mkdir(parents=True)
    shutil.copyfile(REAL_SEED, flat_seed)
    assert not (store_root / "defaults").exists()

    # 真正的解析：store 根下只有扁平种子时也应命中。
    assert catalog_flow.catalog_seed_path(str(store_root)) == flat_seed

    monkeypatch.delenv("FREEDECKCY_DISABLE_CATALOG_SEED", raising=False)
    monkeypatch.setattr(catalog_flow, "catalog_seed_path", lambda plugin_root=None: flat_seed)
    catalog = _SeedCatalog()
    catalog.csv_path = ""
    service = object.__new__(catalog_flow.CatalogFlowMixin)
    service.catalog = catalog
    service.store = _SeedStore(tmp_path / "tianyi" / "state.json")
    assert asyncio.run(service.restore_bundled_catalog_seed()) is True
    assert catalog.entries
    assert Path(catalog.csv_path).is_file()


def test_node_fallback_lives_under_py_modules_not_backend(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Store 适配：backend/ 会触发 CLI custom backend 校验，Node 回退迁到 py_modules/node_fallback/。"""
    assert not (REPO_ROOT / "backend").exists()
    fallback = REPO_ROOT / "py_modules" / "node_fallback"
    for name in ("tianyi_share_resolver.js", "tianyi_cloud_upload.js", "tianyi_cloud_upload.cjs"):
        assert (fallback / name).is_file()
    assert tianyi_client._JS_SHARE_RESOLVER_RELATIVE_PATH == (
        "py_modules",
        "node_fallback",
        "tianyi_share_resolver.js",
    )
    monkeypatch.setenv("DECKY_PLUGIN_DIR", str(REPO_ROOT))
    assert tianyi_client._get_js_share_resolver_path() == str(fallback / "tianyi_share_resolver.js")
    assert tianyi_client._get_js_cloud_upload_path() == str(fallback / "tianyi_cloud_upload.js")
