# -*- coding: utf-8 -*-
"""游戏库「随机发现」：默认顺序动态变化、同 seed 分页稳定、显式排序保持确定性。

覆盖：
  - GameCatalog.list(sort="discover", seed=...) 同 seed 稳定、不同 seed 顺序不同；
  - 同一 seed 的连续分页不重不漏（可续页）；
  - 缺省 seed 时响应回传 seed 供续页；
  - sort="" 默认排序与 title/size 排序未被随机化；
  - RPC/HTTP 透传 seed；前端默认随机发现 + 换一批按钮/动态 hero/i18n 词条静态契约。
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path

from aiohttp.test_utils import make_mocked_request

import game_catalog
import main
import tianyi_http
from game_catalog import GameCatalog, GameCatalogEntry

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_catalog(count: int = 80) -> GameCatalog:
    catalog = GameCatalog(str(REPO_ROOT / "does-not-exist.csv"))
    catalog.entries = [
        GameCatalogEntry(
            game_id=f"g{i:03d}",
            title=f"Game {i:03d}",
            category_parent="PC",
            categories="动作冒险" if i % 2 else "休闲益智",
            down_url=f"https://cloud.189.cn/t/share{i:03d}",
            pwd="",
            openpath="",
            size_bytes=1000 + i,
            size_text="1 GB",
            platform="pc",
            server="t",
        )
        for i in range(count)
    ]
    return catalog


def _ids(result: dict) -> list[str]:
    return [str(item["game_id"]) for item in result["items"]]


def test_discover_same_seed_is_stable_and_pages_cover_all() -> None:
    catalog = _make_catalog()
    first = catalog.list(sort="discover", seed="seed-a", page_size=17)
    again = catalog.list(sort="discover", seed="seed-a", page_size=17)
    assert _ids(first) == _ids(again)
    assert first["sort"] == "discover"
    assert first["seed"] == "seed-a"
    assert first["total"] == 80

    seen: list[str] = []
    for page in range(1, 6):
        result = catalog.list(sort="discover", seed="seed-a", page=page, page_size=17)
        seen.extend(_ids(result))
    assert len(seen) == 80
    assert len(set(seen)) == 80
    assert set(seen) == {f"g{i:03d}" for i in range(80)}


def test_discover_different_seed_changes_order() -> None:
    catalog = _make_catalog()
    a = _ids(catalog.list(sort="discover", seed="seed-a", page_size=30))
    b = _ids(catalog.list(sort="discover", seed="seed-b", page_size=30))
    assert a != b, "不同 seed 应换一批游戏"
    # 不是固定按目录顺序：随机页与默认首页不同（允许极小概率碰巧，但 30 个全同不可接受）
    assert a != [f"g{i:03d}" for i in range(30)]


def test_discover_missing_seed_returns_reusable_seed() -> None:
    catalog = _make_catalog()
    first = catalog.list(sort="discover", page_size=20)
    assert first["seed"], "缺省 seed 时应生成并回传"
    second = catalog.list(sort="discover", seed=first["seed"], page=2, page_size=20)
    assert set(_ids(first)).isdisjoint(_ids(second))


def test_explicit_sorts_remain_deterministic() -> None:
    catalog = _make_catalog()
    default = _ids(catalog.list(page_size=10))
    assert default == [f"g{i:03d}" for i in range(10)]
    assert _ids(catalog.list(sort="title", page_size=10)) == default
    assert _ids(catalog.list(sort="size_desc", page_size=3)) == ["g079", "g078", "g077"]
    assert _ids(catalog.list(sort="size_asc", page_size=3)) == ["g000", "g001", "g002"]
    # 随机排序对显式 title/size 无影响
    assert catalog.list(sort="title")["seed"] == ""
    assert catalog.list(sort="size_desc")["sort"] == "size_desc"


def test_rpc_forwards_discover_seed_and_sort() -> None:
    plugin = main.Plugin()
    captured: dict = {}

    class _FakeService:
        async def list_catalog(self, **kwargs):
            captured.update(kwargs)
            return {
                "total": 0, "page": 1, "page_size": 30, "items": [],
                "platforms": [], "categories": [],
            }

    plugin.tianyi_service = _FakeService()
    result = asyncio.run(plugin.list_tianyi_catalog(payload={
        "sort": "discover", "seed": "rpc-seed", "page": 2, "page_size": 30,
    }))
    assert result["status"] == "success"
    assert captured["sort"] == "discover"
    assert captured["seed"] == "rpc-seed"
    assert captured["page"] == 2


def test_http_catalog_forwards_seed(monkeypatch) -> None:
    captured: dict = {}

    class _FakeService:
        async def list_catalog(self, query, page, page_size, **kwargs):
            captured.update({"query": query, "page": page, "page_size": page_size, **kwargs})
            return {"total": 0, "page": 1, "page_size": 30, "items": [], "platforms": [], "categories": []}

    monkeypatch.setattr(tianyi_http, "_service", lambda plugin: _FakeService())
    request = make_mocked_request(
        "GET", "/api/tianyi/catalog?sort=discover&seed=http-seed&page=2&page_size=30"
    )
    response = asyncio.run(tianyi_http.handle_catalog(request, object()))
    assert response.status == 200
    assert captured["sort"] == "discover"
    assert captured["seed"] == "http-seed"


def test_ui_defaults_to_discover_and_can_shuffle() -> None:
    source = (REPO_ROOT / "src" / "index.tsx").read_text(encoding="utf-8")
    # 默认进入随机发现，且带随机 seed 生成器（每次打开/换一批新 seed）。
    assert 'const [sort, setSort] = SP_REACT.useState(LIBRARY_DISCOVER_SORT);' in source
    assert "const [discoverSeed, setDiscoverSeed] = SP_REACT.useState(() => makeLibraryDiscoverSeed());" in source
    assert "const discoverSeedRef = SP_REACT.useRef(discoverSeed);" in source
    assert "const LIBRARY_DISCOVER_SORT = \"discover\";" in source
    assert "crypto.getRandomValues(values)" in source
    # 请求携带 seed；loadMore 复用同一 seed ref（分页稳定）。
    assert "const requestSeed = sort === LIBRARY_DISCOVER_SORT ? discoverSeedRef.current : \"\";" in source
    assert "seed: requestSeed," in source
    # 排序选项 + 换一批 + 动态 hero 文案。
    assert '{ data: LIBRARY_DISCOVER_SORT, label: "随机发现" }' in source
    assert 'children: "每 15 秒自动换一批"' in source
    assert "sort === LIBRARY_DISCOVER_SORT ? \"推荐 · 随机发现\" : \"推荐 · 最近更新\"" in source
    assert "renderChips(sortOptions, sort, onPickSort)" in source
    assert "discoverSeedRef.current = next;" in source
    # 默认随机发现不应被当成“已筛选”，保留 hero / 分类货架。
    assert 'const hasActiveFilters = Boolean(activeQuery || platform || category || (sort && sort !== LIBRARY_DISCOVER_SORT));' in source
    # 清空筛选回到随机发现。
    reset_block = source[source.index("const resetSearch = SP_REACT.useCallback"):]

    assert "setSort(LIBRARY_DISCOVER_SORT);" in reset_block
    assert "rollDiscoverSeed();" in reset_block
    # 顶层“刷新”也换一批（随机发现时）。
    refresh_block = source[source.index("const refreshCatalog = SP_REACT.useCallback"):]
    refresh_block = refresh_block[: refresh_block.index("}, [loadCatalog, loadInstalled")]
    assert "if (sort === LIBRARY_DISCOVER_SORT)" in refresh_block
    assert "rollDiscoverSeed();" in refresh_block
    # 换一批/重新选随机发现也走 rollDiscoverSeed；hook 必须在 resetSearch 之前声明（避免 TDZ）。
    assert "const rollDiscoverSeed = SP_REACT.useCallback" in source
    assert source.index("const rollDiscoverSeed = SP_REACT.useCallback") < source.index("const resetSearch = SP_REACT.useCallback")
    assert "rollDiscoverSeed();" in source[source.index("const rerollDiscover = SP_REACT.useCallback"):][:500]
    # 最近更新 shelf 也从最多 50 条新增里按同一 seed 轮换 12 条。
    assert "getTianyiCatalogUpdate({ max_items: 50 })" in source
    assert "function pickRecentByDiscoverSeed(items, seed, limit = 12)" in source
    assert "const visibleCatalogUpdateItems = SP_REACT.useMemo(() => pickRecentByDiscoverSeed(catalogUpdate.items, discoverSeed, 12)" in source
    assert "visibleCatalogUpdateItems.map((item) => (" in source


def test_ui_auto_rotates_discover_on_timer_without_manual_button() -> None:
    """默认随机发现必须自动轮换（不再要求点“换一批”），并具备暂停/防打断条件。"""
    source = (REPO_ROOT / "src" / "index.tsx").read_text(encoding="utf-8")
    # 手动“换一批”按钮已移除，改为自动轮换提示。
    assert 'onClick: () => rerollDiscover(), disabled: loadingCatalog, children: "换一批"' not in source
    assert "LIBRARY_DISCOVER_AUTO_ROTATE_MS = 15000" in source
    assert 'children: "每 15 秒自动换一批"' in source
    # 定时器：setInterval + cleanup，页面隐藏/详情打开时跳过。
    assert "const timer = window.setInterval(() => {" in source
    assert "}, LIBRARY_DISCOVER_AUTO_ROTATE_MS);" in source
    assert "return () => window.clearInterval(timer);" in source
    rotate_effect = source[source.index("// 游戏库“自动换”"):]
    rotate_effect = rotate_effect[: rotate_effect.index('    SP_REACT.useEffect(() => {\n        if (tab !== "installed")')]
    assert "if (document.hidden || libraryDetailOpenRef.current)" in rotate_effect
    assert "root.scrollTop > 96" in rotate_effect
    assert "rerollDiscover();" in rotate_effect
    assert "[discoverAutoCandidate, loadingCatalog, rerollDiscover]" in rotate_effect
    # 自动轮换候选条件：只在默认随机发现首页且无搜索/筛选/批量/处理中/健康检查时启用。
    assert "const discoverAutoCandidate = tab === \"catalog\"" in source
    # 声明顺序：candidate 必须早于定时器 effect 的依赖数组（避免 TDZ），rerollDiscover 也要先声明。
    assert source.index("const discoverAutoCandidate =") < source.index("// 游戏库“自动换”")
    assert source.index("const rerollDiscover = SP_REACT.useCallback") < source.index("// 游戏库“自动换”")
    candidate = source[source.index("const discoverAutoCandidate ="):]
    candidate = candidate[: candidate.index(";", candidate.index("catalog.items.length > 0")) + 1]
    for needle in ["sort === LIBRARY_DISCOVER_SORT", "!activeQuery", "!platform", "!category", "!filtersOpen", "!batchMode", "!busyKey", "!healthBusy", "page === 1", "pageSizeReady", "catalog.items.length > 0"]:
        assert needle in candidate, needle
    # 打开详情暂停；关闭/开始安装/catch 时恢复。
    assert "libraryDetailOpenRef.current = true;" in source
    assert source.count("libraryDetailOpenRef.current = false;") >= 4
    assert "const libraryDetailOpenRef = SP_REACT.useRef(false);" in source
    # 仍保留手动快捷：点击当前“随机发现”排序 chip 会立即换 seed（onPickSort）。
    assert "if (next === LIBRARY_DISCOVER_SORT) {" in source
    assert "rollDiscoverSeed();" in source[source.index("const onPickSort = SP_REACT.useCallback"):][:1000]


def test_i18n_entries_for_discover() -> None:
    text = (REPO_ROOT / "src" / "i18n.en.ts").read_text(encoding="utf-8")
    assert '"随机发现": "Discover"' in text
    assert '"每 15 秒自动换一批": "Auto-shuffle every 15s"' in text
    assert '"推荐 · 随机发现": "Featured · Random Picks"' in text
