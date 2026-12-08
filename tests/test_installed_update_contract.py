"""已安装游戏更新（installed-update）跨层契约测试。

本文件固定「已安装游戏更新」功能对外承诺的最小契约面，实现细节由
``tests/test_installed_updates.py``（service 域）与
``tests/test_installed_updates_rpc.py``（callable / 本地 HTTP）覆盖，这里只守：

1. ``TianyiService`` 暴露 ``check_installed_updates`` / ``update_installed_game``；
2. 已安装视图（``list_installed_games`` 与面板预览）固定带
   ``update_available`` / ``catalog_title`` / ``latest_size_bytes`` 三个字段，
   缺目录条目 / 旧记录时也有稳定默认值；
3. 上述接口的**返回键集合稳定**：空输入、建立基线、发现更新三种场景顶层键一致，
   更新项键一致，``update_installed_game`` 成功 / 未创建任务两种结果键一致，
   ——UI 可以放心按固定字段读取；
4. ``main.Plugin`` 暴露 ``check_tianyi_installed_updates`` /
   ``update_tianyi_installed_game``，沿用 ``{status, data|message}`` 包装；
5. ``tianyi_http`` 注册 ``GET /api/tianyi/installed/updates`` 与
   ``POST /api/tianyi/installed/update``；
6. ``src/index.tsx`` 引用两个 callable，并在已安装卡片上渲染更新徽章 / 更新按钮。

全部离线：假 decky、临时目录 + ``TianyiService.__new__`` 轻量桩，不联网、
不读写真实状态目录。
"""

from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from aiohttp import web

import main
import tianyi_http
from game_catalog import GameCatalogEntry
from tianyi_service import TianyiService
from tianyi_store import (
    TianyiInstalledGame,
    TianyiSettings,
    catalog_entry_signature,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"

# 视图里新增的三个字段（QAM 原生面板 + 网页已安装页共用）。
INSTALLED_UPDATE_FIELDS = ("update_available", "catalog_title", "latest_size_bytes")

# check_installed_updates 顶层返回键（空输入 / 基线 / 更新三种场景必须一致）。
CHECK_RESULT_KEYS = {"checked", "updates", "baselined", "message"}

# check_installed_updates 每个更新项的键（UI 按此读取）。
CHECK_UPDATE_ITEM_KEYS = {
    "game_id",
    "title",
    "catalog_title",
    "platform",
    "size_bytes",
    "latest_size_bytes",
    "has_update",
}

# update_installed_game 自有返回键（在 reinstall 结果之上补充）。
UPDATE_RESULT_KEYS = {
    "game_id",
    "title",
    "catalog_title",
    "platform",
    "size_bytes",
    "latest_size_bytes",
    "has_update",
    "update_available",
    "had_update",
    "catalog_signature",
    "message",
}
# reinstall_installed_game 的结果原样透传（tasks / reused 由安装链路定义）。
UPDATE_PASSTHROUGH_KEYS = {"tasks", "reused"}


# ---------------------------------------------------------------------------
# 测试桩：不实例化完整服务（避免 initialize 联网/落盘），只挂已安装域依赖。
# ---------------------------------------------------------------------------


class _SaveCounter:
    """替代 store.save 的计数器（check/update 的基线落盘走 asyncio.to_thread）。"""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self) -> None:
        self.calls += 1


def _entry(**overrides) -> GameCatalogEntry:
    """构造目录条目（默认字段齐全的 PC 条目）。"""
    payload = {
        "game_id": "g1",
        "title": "Demo Game",
        "category_parent": "5",
        "categories": "动作",
        "down_url": "https://cloud.189.cn/t/abcdef",
        "pwd": "",
        "openpath": "Demo Game/game.exe",
        "size_bytes": 1024,
        "size_text": "1 KB",
        "platform": "pc",
        "server": "t",
        "steam_appid": 0,
    }
    payload.update(overrides)
    return GameCatalogEntry(**payload)


def _service(tmp_path: Path, entries=None) -> TianyiService:
    """最小可用的 TianyiService 桩：只挂已安装更新域需要的属性。"""
    service = TianyiService.__new__(TianyiService)
    store = SimpleNamespace(installed_games=[], save=_SaveCounter())
    store.settings = TianyiSettings(
        download_dir=str(tmp_path / "downloads"),
        install_dir=str(tmp_path / "games"),
    )
    service.store = store
    service.plugin = SimpleNamespace(downloads_dir=str(tmp_path), server_running=False, server_port=0)
    service.plugin_dir = str(tmp_path)
    catalog_entries = list(entries or [])
    service.catalog = SimpleNamespace(
        entries=catalog_entries,
        get_by_game_id=lambda game_id: next(
            (item for item in catalog_entries if item.game_id == game_id), None
        ),
    )
    service._invalidate_panel_cache = lambda **kwargs: None
    return service


def _record(tmp_path: Path, game_id: str = "g1", *, signature: str = "", **overrides) -> TianyiInstalledGame:
    """构造已安装记录（安装目录真实存在，避免面板预览过滤）。"""
    install_path = tmp_path / "games" / f"game-{game_id}"
    install_path.mkdir(parents=True, exist_ok=True)
    payload = {
        "game_id": game_id,
        "game_title": f"Demo {game_id}",
        "install_path": str(install_path),
        "source_path": "",
        "size_bytes": 512,
        "platform": "pc",
        "catalog_signature": signature,
    }
    payload.update(overrides)
    return TianyiInstalledGame(**payload)


def _run(coro):
    """在独立事件循环里跑协程（与既有测试保持 asyncio.run 风格）。"""
    return asyncio.run(coro)


# ---------------------------------------------------------------------------
# 1. TianyiService 入口
# ---------------------------------------------------------------------------


def test_service_exposes_installed_update_entrypoints() -> None:
    """TianyiService 必须提供协程版 check_installed_updates / update_installed_game。"""
    for name in ("check_installed_updates", "update_installed_game"):
        method = getattr(TianyiService, name, None)
        assert callable(method), f"TianyiService.{name} 缺失"
        assert inspect.iscoroutinefunction(method), f"TianyiService.{name} 必须是协程（面板/HTTP 都 await）"


# ---------------------------------------------------------------------------
# 2. 已安装视图字段契约
# ---------------------------------------------------------------------------


def test_installed_view_exposes_update_fields_on_every_item(tmp_path: Path) -> None:
    """list_installed_games 每一项都带三个更新字段，且键集合一致。"""
    latest_a = _entry(game_id="g1", title="Demo Game A", size_bytes=2048)
    latest_b = _entry(game_id="g2", title="Demo Game B", size_bytes=4096)
    service = _service(tmp_path, [latest_a, latest_b])
    stale = _record(tmp_path, "g1", signature="stale-signature")
    matching = _record(tmp_path, "g2", signature=catalog_entry_signature(latest_b))
    legacy = _record(tmp_path, "g3", signature="")
    orphan = _record(tmp_path, "g-orphan", signature="whatever")
    service.store.installed_games = [stale, matching, legacy, orphan]

    data = _run(service.list_installed_games())

    assert data["total"] == 4
    items = data["items"]
    # 每个 item 都固定带更新字段；目录命中项之间键集合一致（封面字段是既有实现差异）。
    for item in items:
        for field in INSTALLED_UPDATE_FIELDS:
            assert field in item, f"已安装视图缺少更新字段 {field}"
        assert isinstance(item["update_available"], bool)
        assert isinstance(item["catalog_title"], str)
        assert isinstance(item["latest_size_bytes"], int)

    by_id = {item["game_id"]: item for item in items}
    catalog_hit_key_sets = {frozenset(by_id[game_id].keys()) for game_id in ("g1", "g2")}
    assert len(catalog_hit_key_sets) == 1, f"目录命中项的视图键集合不稳定：{catalog_hit_key_sets}"
    # 目录指纹变化 -> 可更新，并带最新目录标题 / 大小。
    assert by_id["g1"]["update_available"] is True
    assert by_id["g1"]["catalog_title"] == "Demo Game A"
    assert by_id["g1"]["latest_size_bytes"] == 2048
    # 指纹一致 -> 不误报。
    assert by_id["g2"]["update_available"] is False
    assert by_id["g2"]["catalog_title"] == "Demo Game B"
    # 旧记录无基线 -> 首次不报更新（由 check_installed_updates 建基线）。
    assert by_id["g3"]["update_available"] is False
    # 目录里没有该条目 -> 稳定默认值，不报更新。
    assert by_id["g-orphan"]["update_available"] is False
    assert by_id["g-orphan"]["catalog_title"] == ""
    assert by_id["g-orphan"]["latest_size_bytes"] == 0


def test_installed_panel_preview_carries_update_fields(tmp_path: Path) -> None:
    """QAM 面板预览（_build_installed_summary）同样带更新字段。"""
    latest = _entry(game_id="g1", title="Demo Game", size_bytes=2048)
    service = _service(tmp_path, [latest])
    service.store.installed_games = [_record(tmp_path, "g1", signature="stale-signature")]

    summary = service._build_installed_summary(limit=8, persist=False)

    assert summary["total"] == 1
    preview = summary["preview"][0]
    for field in INSTALLED_UPDATE_FIELDS:
        assert field in preview, f"面板预览缺少更新字段 {field}"
    assert preview["update_available"] is True
    assert preview["catalog_title"] == "Demo Game"
    assert preview["latest_size_bytes"] == 2048


# ---------------------------------------------------------------------------
# 3. 返回键稳定性
# ---------------------------------------------------------------------------


def test_check_installed_updates_return_keys_are_stable(tmp_path: Path) -> None:
    """空输入 / 建基线 / 发现更新三种场景顶层键与更新项键保持一致。"""
    latest = _entry(game_id="g1", title="Demo Game", size_bytes=2048)
    service = _service(tmp_path, [latest])
    save: _SaveCounter = service.store.save

    # 场景 A：还没有已安装游戏。
    empty = _run(service.check_installed_updates())
    assert set(empty) == CHECK_RESULT_KEYS, f"空输入返回键漂移：{sorted(empty)}"
    assert empty["checked"] == 0
    assert empty["updates"] == []
    assert empty["baselined"] == 0
    assert isinstance(empty["message"], str) and empty["message"]
    assert save.calls == 0

    # 场景 B：旧记录无目录指纹 -> 首次只建立基线，不报更新，并落盘。
    legacy = _record(tmp_path, "g1", signature="")
    service.store.installed_games = [legacy]
    baselined = _run(service.check_installed_updates())
    assert set(baselined) == CHECK_RESULT_KEYS, f"基线场景返回键漂移：{sorted(baselined)}"
    assert baselined["checked"] == 1
    assert baselined["updates"] == []
    assert baselined["baselined"] == 1
    assert legacy.catalog_signature == catalog_entry_signature(latest)
    assert save.calls == 1

    # 场景 C：目录条目变化 -> 报更新；顶层键与更新项键固定。
    legacy.catalog_signature = "stale-signature"
    save.calls = 0
    updated = _run(service.check_installed_updates())
    assert set(updated) == CHECK_RESULT_KEYS, f"更新场景返回键漂移：{sorted(updated)}"
    assert updated["checked"] == 1
    assert updated["baselined"] == 0
    assert save.calls == 0, "只读检查不应在无基线时写 state.json"
    assert len(updated["updates"]) == 1
    item = updated["updates"][0]
    assert set(item) == CHECK_UPDATE_ITEM_KEYS, f"更新项返回键漂移：{sorted(item)}"
    assert item["game_id"] == "g1"
    assert item["has_update"] is True
    assert item["catalog_title"] == "Demo Game"
    assert item["latest_size_bytes"] == 2048


def test_check_installed_updates_skips_games_missing_from_catalog(tmp_path: Path) -> None:
    """目录里没有条目的已安装游戏被跳过，但返回键集合不变。"""
    service = _service(tmp_path, [])
    service.store.installed_games = [_record(tmp_path, "g-orphan", signature="")]

    result = _run(service.check_installed_updates())

    assert set(result) == CHECK_RESULT_KEYS
    assert result["checked"] == 1
    assert result["updates"] == []
    assert result["baselined"] == 0


def _fake_reinstall(tasks, reused=False):
    """返回固定 reinstall_installed_game 结果，记录调用参数。"""
    calls = []

    async def _call(game_id=None, **kwargs):
        calls.append((game_id, kwargs))
        return {"tasks": list(tasks), "reused": bool(reused)}

    return _call, calls


def test_update_installed_game_return_keys_stable_on_start_and_noop(tmp_path: Path) -> None:
    """update_installed_game 成功 / 未创建任务两种结果键集合一致。"""
    latest = _entry(game_id="g1", title="Demo Game", size_bytes=2048)
    service = _service(tmp_path, [latest])
    record = _record(tmp_path, "g1", signature="stale-signature")
    service.store.installed_games = [record]
    save: _SaveCounter = service.store.save

    # 成功：创建任务后刷新目录指纹基线。
    started_stub, started_calls = _fake_reinstall([{"task_id": "t1"}])
    service.reinstall_installed_game = started_stub
    started = _run(service.update_installed_game("g1"))
    assert set(started) == UPDATE_RESULT_KEYS | UPDATE_PASSTHROUGH_KEYS, sorted(started)
    assert started["game_id"] == "g1"
    assert started["tasks"] == [{"task_id": "t1"}]
    assert started["had_update"] is True
    assert started["has_update"] is False
    assert started["update_available"] is False
    assert started["catalog_signature"] == catalog_entry_signature(latest)
    assert record.catalog_signature == catalog_entry_signature(latest)
    assert save.calls == 1
    assert started_calls == [("g1", {})]

    # 未创建任务：保持可更新提示，键集合与成功路径一致。
    record.catalog_signature = "stale-signature"
    save.calls = 0
    noop_stub, _noop_calls = _fake_reinstall([], reused=False)
    service.reinstall_installed_game = noop_stub
    noop = _run(service.update_installed_game("g1"))
    assert set(noop) == set(started), f"update 返回键在无任务时漂移：{sorted(noop)}"
    assert noop["has_update"] is True
    assert noop["update_available"] is True
    assert record.catalog_signature == "stale-signature"
    assert save.calls == 0
    assert isinstance(noop["message"], str) and noop["message"]


def test_update_installed_game_rejects_unknown_game(tmp_path: Path) -> None:
    """未安装的游戏 id 直接报错（与其它已安装域接口一致）。"""
    service = _service(tmp_path, [_entry()])

    with pytest.raises(ValueError):
        _run(service.update_installed_game("not-installed"))


def test_update_installed_game_keeps_baseline_when_reinstall_fails(tmp_path: Path) -> None:
    """reinstall 抛错时不刷新目录指纹，仍保留可更新状态。"""
    latest = _entry(game_id="g1", title="Demo Game", size_bytes=2048)
    service = _service(tmp_path, [latest])
    record = _record(tmp_path, "g1", signature="stale-signature")
    service.store.installed_games = [record]
    save: _SaveCounter = service.store.save

    async def _boom(game_id=None, **kwargs):
        raise ValueError("安装任务创建失败")

    service.reinstall_installed_game = _boom
    with pytest.raises(ValueError):
        _run(service.update_installed_game("g1"))

    assert record.catalog_signature == "stale-signature"
    assert save.calls == 0


# ---------------------------------------------------------------------------
# 4. main.Plugin callable 契约
# ---------------------------------------------------------------------------


class _FakeUpdatesService:
    """main.Plugin 转发用的最小 service 桩。"""

    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple, dict]] = []
        self.result = {
            "checked": 1,
            "updates": [],
            "baselined": 0,
            "message": "已安装游戏均为最新版本",
        }
        self.update_result = {"game_id": "g1", "tasks": [{"task_id": "t1"}]}

    async def check_installed_updates(self):
        self.calls.append(("check_installed_updates", (), {}))
        return dict(self.result)

    async def update_installed_game(self, game_id):
        self.calls.append(("update_installed_game", (game_id,), {}))
        return dict(self.update_result)


class _FakePlugin:
    def __init__(self, service) -> None:
        self.tianyi_service = service


def _plugin_with(service) -> main.Plugin:
    """构造注入了假 service 的 Plugin；不执行 _main，不启动本地服务。"""
    plugin = main.Plugin()
    plugin.tianyi_service = service
    return plugin


def test_main_plugin_exposes_installed_update_callables() -> None:
    """Decky RPC 面：两个 callable 存在、为协程且参数形状固定。"""
    for name in ("check_tianyi_installed_updates", "update_tianyi_installed_game"):
        method = getattr(main.Plugin, name, None)
        assert callable(method), f"main.Plugin.{name} 缺失"
        assert inspect.iscoroutinefunction(method), f"main.Plugin.{name} 必须是协程"

    check_params = list(inspect.signature(main.Plugin.check_tianyi_installed_updates).parameters)
    assert check_params == ["self"]
    update_params = list(inspect.signature(main.Plugin.update_tianyi_installed_game).parameters)
    assert update_params == ["self", "payload", "game_id"]


def test_main_plugin_wraps_installed_update_payloads() -> None:
    """两个 callable 都沿用 {status, data} 包装，并转发到 service。"""
    service = _FakeUpdatesService()
    plugin = _plugin_with(service)

    checked = _run(plugin.check_tianyi_installed_updates())
    assert set(checked) == {"status", "data"}
    assert checked["status"] == "success"
    assert checked["data"] == service.result
    assert service.calls == [("check_installed_updates", (), {})]

    updated = _run(plugin.update_tianyi_installed_game({"game_id": "g1"}))
    assert set(updated) == {"status", "data"}
    assert updated["status"] == "success"
    assert updated["data"]["game_id"] == "g1"
    assert service.calls[-1] == ("update_installed_game", ("g1",), {})

    missing = _run(plugin.update_tianyi_installed_game({"game_id": "  "}))
    assert set(missing) == {"status", "message", "data"}
    assert missing["status"] == "error"
    assert "game_id" in missing["message"]
    assert missing["data"] == {}


# ---------------------------------------------------------------------------
# 5. tianyi_http 路由契约
# ---------------------------------------------------------------------------


def test_tianyi_http_registers_installed_update_routes() -> None:
    """本地网页层注册两条已安装更新路由，且 handler 可调用。"""
    app = web.Application()
    tianyi_http.setup_routes(app, _FakePlugin(_FakeUpdatesService()))
    routes = {
        (route.method, route.resource.canonical)
        for route in app.router.routes()
        if route.resource is not None
    }

    assert ("GET", "/api/tianyi/installed/updates") in routes
    assert ("POST", "/api/tianyi/installed/update") in routes
    assert callable(tianyi_http.handle_installed_updates)
    assert callable(tianyi_http.handle_installed_update)


# ---------------------------------------------------------------------------
# 6. src/index.tsx 接线契约（UI 只做文本级契约，不跑 JS 构建）
# ---------------------------------------------------------------------------


def _index_source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


def _callable_identifier(source: str, callable_name: str) -> str:
    """从 `const x = callable("<name>")` 反查前端里的调用标识符。"""
    match = re.search(
        r'const\s+(\w+)\s*=\s*callable\(\s*["\']' + re.escape(callable_name) + r'["\']\s*\)',
        source,
    )
    assert match is not None, f"src/index.tsx 未引用 callable({callable_name!r})"
    return match.group(1)


def test_index_tsx_references_installed_update_callables() -> None:
    """前端必须引用两个新 callable，并在声明之外真正调用（不是死代码）。"""
    source = _index_source()
    for callable_name in ("check_tianyi_installed_updates", "update_tianyi_installed_game"):
        identifier = _callable_identifier(source, callable_name)
        usages = len(re.findall(rf"\b{re.escape(identifier)}\s*\(", source))
        assert usages >= 2, f"{identifier} 只有声明没有调用点（callable={callable_name}）"


def test_index_tsx_renders_update_badge_and_button() -> None:
    """已安装卡片渲染更新徽章（update_available 条件）和更新按钮。"""
    source = _index_source()
    # 渲染层必须读取后端视图里的 update_available 字段。
    assert source.count("update_available") >= 1, "src/index.tsx 未读取 update_available 视图字段"
    # 徽章：卡片组件有 updateBadge 插槽 + 专用 CSS 样式 + “可更新”文案。
    assert "updateBadge" in source, "已安装卡片未接入 updateBadge 徽章插槽"
    assert "fdc-update" in source, "缺少更新徽章的样式（fdc-update）"
    assert re.search(r"可更新|有更新|待更新|更新可用|新版本", source), "src/index.tsx 未渲染“可更新”徽章文案"
    # 更新按钮必须接到 update_tianyi_installed_game callable 上（声明之外有调用点）。
    updater = _callable_identifier(source, "update_tianyi_installed_game")
    assert len(re.findall(rf"\b{re.escape(updater)}\s*\(", source)) >= 2, (
        "更新按钮未调用 update_tianyi_installed_game"
    )


def test_index_tsx_consumes_update_view_fields() -> None:
    """前端读取视图新增的三个字段（update_available / catalog_title / latest_size_bytes）。"""
    source = _index_source()
    for field in INSTALLED_UPDATE_FIELDS:
        assert re.search(rf"\.{re.escape(field)}\b", source), f"src/index.tsx 未读取视图字段 {field}"


def test_index_tsx_callable_names_match_plugin_rpcs() -> None:
    """前端 callable 名与 main.Plugin 的 RPC 名对齐（防前后端命名漂移）。"""
    source = _index_source()
    for callable_name in ("check_tianyi_installed_updates", "update_tianyi_installed_game"):
        _callable_identifier(source, callable_name)  # 确保前端确实引用
        assert callable(getattr(main.Plugin, callable_name, None)), (
            f"src/index.tsx 调用 {callable_name}，但 main.Plugin 未暴露该 RPC"
        )
