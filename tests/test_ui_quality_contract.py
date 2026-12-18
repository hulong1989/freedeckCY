"""v0.58.22 前端质量契约测试：分页设置、确认框 i18n 包装、详情区块错误边界。

全部离线：静态解析 ``src/index.tsx`` + 直接调用 ``tianyi_store`` / ``main.Plugin``
的 page_size 契约，不启动 Node / 浏览器 / Decky 运行时。
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest

import main
from tianyi_store import TianyiStateStore

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"


@pytest.fixture(scope="session")
def index_source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


def _slice_top_level(source: str, name: str) -> str:
    """返回顶层 ``function name(`` / ``class name `` 到下一个顶层声明之间的源码。"""
    start = source.find(f"function {name}(")
    if start == -1:
        start = source.find(f"class {name} ")
    assert start != -1, f"src/index.tsx 中找不到顶层声明 {name}"
    rest = source[start + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.MULTILINE)
    end = len(source) if next_decl is None else start + 1 + next_decl.start()
    return source[start:end]


def _const_int(source: str, name: str) -> int:
    match = re.search(rf"^const\s+{re.escape(name)}\s*=\s*(\d+)\s*;", source, re.MULTILINE)
    assert match, f"src/index.tsx 缺少常量 {name}"
    return int(match.group(1))


def _const_int_list(source: str, name: str) -> list[int]:
    match = re.search(rf"^const\s+{re.escape(name)}\s*=\s*\[([^\]]*)\]\s*;", source, re.MULTILINE)
    assert match, f"src/index.tsx 缺少常量列表 {name}"
    return [int(part.strip()) for part in match.group(1).split(",") if part.strip()]


# ---------------------------------------------------------------------------
# 1) 分页设置：LibraryPage 读取 page_size，选项 20/30/50/80/100，clamp 20–100
# ---------------------------------------------------------------------------


def test_page_size_constants_and_options_are_reachable(index_source: str) -> None:
    """默认 30、范围 20–100、选项 20/30/50/80/100（不再提供不可达的 150/200）。"""
    assert _const_int(index_source, "DEFAULT_PAGE_SIZE") == 30
    assert _const_int(index_source, "PAGE_SIZE_MIN") == 20
    assert _const_int(index_source, "PAGE_SIZE_MAX") == 100
    values = _const_int_list(index_source, "PAGE_SIZE_VALUES")
    assert values == [20, 30, 50, 80, 100], f"PAGE_SIZE_VALUES 应为 20/30/50/80/100，实际 {values}"
    assert 150 not in values and 200 not in values
    assert "const PAGE_SIZE_OPTIONS = PAGE_SIZE_VALUES.map(" in index_source, (
        "PAGE_SIZE_OPTIONS 必须直接由 PAGE_SIZE_VALUES 生成，避免选项与 clamp 漂移"
    )


def test_page_size_clamp_helpers_cover_legacy_values(index_source: str) -> None:
    """clampPageSize 回退默认 30 并限制在 20–100；旧值 150/200 在设置页归一到合法选项。"""
    assert re.search(
        r"function\s+clampPageSize\(value\)\s*\{.*?return\s+DEFAULT_PAGE_SIZE;.*?"
        r"Math\.max\(PAGE_SIZE_MIN,\s*Math\.min\(PAGE_SIZE_MAX,\s*Math\.round\(numeric\)\)\)",
        index_source,
        re.S,
    ), "clampPageSize 必须实现默认 30 回退与 20–100 限制"
    option_fn = re.search(r"function\s+pageSizeOptionValue\(value\)\s*\{(.*?)\n\}", index_source, re.S)
    assert option_fn, "缺少 pageSizeOptionValue() 用于旧值归一到合法选项"
    body = option_fn.group(1)
    assert "clampPageSize(value)" in body, "pageSizeOptionValue 应先 clamp"
    assert "PAGE_SIZE_VALUES.includes(clamped)" in body, "pageSizeOptionValue 应识别合法选项"


def test_settings_page_and_payload_use_shared_clamp(index_source: str) -> None:
    """EMPTY_SETTINGS / toPayload / 设置页下拉都使用统一默认值、clamp 与新文案。"""
    empty_settings = re.search(r"const EMPTY_SETTINGS = \{(.*?)\n\};", index_source, re.S)
    assert empty_settings and "page_size: DEFAULT_PAGE_SIZE," in empty_settings.group(1), (
        "EMPTY_SETTINGS.page_size 应使用 DEFAULT_PAGE_SIZE（默认 30）"
    )
    to_payload = _slice_top_level(index_source, "toPayload")
    assert "page_size: clampPageSize(settings.page_size)," in to_payload, (
        "toPayload 必须把 page_size clamp 到 20–100"
    )
    assert "Math.max(10, Math.min(200" not in index_source, "旧的 10–200 分页 clamp 应移除"
    assert "settings.page_size || 50" not in index_source, "旧的 50 回退应移除，统一默认 30"

    settings_page = _slice_top_level(index_source, "SettingsPage")
    assert "rgOptions: PAGE_SIZE_OPTIONS" in settings_page
    assert "selectedOption: pageSizeOptionValue(settings.page_size)" in settings_page, (
        "分页设置下拉必须回显归一化后的当前值（旧 150/200 显示为 100）"
    )
    assert 'description: "游戏列表每页显示条数（20–100）"' in settings_page, (
        "分页数量说明应写明 20–100 范围"
    )
    assert "const nextValue = clampPageSize(option?.data);" in settings_page
    assert "if (nextValue === clampPageSize(settings.page_size))" in settings_page
    assert "savePatch({ page_size: nextValue }" in settings_page


def test_library_page_reads_page_size_setting_with_30_fallback(index_source: str) -> None:
    """LibraryPage 必须读取设置页 page_size（clamp 20–100），失败/未就绪时保持默认 30。"""
    library = _slice_top_level(index_source, "LibraryPage")
    assert "const pageSize = 30;" not in library, "LibraryPage 不应再硬编码 pageSize = 30"
    assert "const [pageSize, setPageSize] = SP_REACT.useState(DEFAULT_PAGE_SIZE);" in library, (
        "LibraryPage 应以 DEFAULT_PAGE_SIZE(30) 初始化分页状态"
    )
    assert "const [pageSizeReady, setPageSizeReady] = SP_REACT.useState(false);" in library
    assert "SP_REACT.useState({ total: 0, page: 1, page_size: DEFAULT_PAGE_SIZE, items: [] })" in library
    assert re.search(
        r"getTianyiPanelState\(\{\s*poll_mode:\s*PANEL_POLL_MODE_BACKGROUND,\s*visible:\s*false,\s*has_focus:\s*false\s*\}\)",
        library,
    ), "LibraryPage 应通过轻量 getTianyiPanelState 读取 settings.page_size"
    assert "setPageSize(clampPageSize(result.data.settings.page_size));" in library, (
        "LibraryPage 读取 page_size 后必须 clamp 到 20–100"
    )
    assert "page_size: pageSize," in library, "listTianyiCatalog 请求必须使用读取到的 pageSize"
    assert "page_size: Number(data.page_size || pageSize)," in library
    assert "}, [activeQuery, platform, category, sort, reloadNonce, pageSize]);" in library, (
        "loadCatalog 依赖必须包含 pageSize，设置变化后重新拉取"
    )
    assert re.search(r"SP_REACT\.useEffect\(\(\)\s*=>\s*\{\s*if\s*\(!pageSizeReady\)\s*return;\s*void loadCatalog\(1\);\s*\},\s*\[loadCatalog, pageSizeReady\]\);", library), (
        "首次目录加载应等待 pageSizeReady，避免先用错误页大小请求"
    )


def test_backend_page_size_default_30_and_cap_100(tmp_path: Path) -> None:
    """store 默认每页 30、持久化上限 100（旧状态 150/200 加载时收敛到 100）。"""
    store = TianyiStateStore(str(tmp_path / "state.json"))
    store.load()
    assert store.settings.page_size == 30, "新建状态默认 page_size 应为 30（与 LibraryPage 默认一致）"
    store.set_settings(page_size=200)
    assert store.settings.page_size == 100, "page_size 上限应统一为 100"
    store.set_settings(page_size=5)
    assert store.settings.page_size == 10, "既有下限 10 保持不变"

    legacy = tmp_path / "legacy-state.json"
    legacy.write_text(json.dumps({"settings": {"page_size": 200}}, ensure_ascii=False), encoding="utf-8")
    reloaded = TianyiStateStore(str(legacy))
    reloaded.load()
    assert reloaded.settings.page_size == 100, "旧状态里的 150/200 加载后应收敛到 100"


def test_list_tianyi_catalog_enforces_max_page_size_100() -> None:
    """RPC list_tianyi_catalog 的 page_size 上限保持 100（与 UI 选项/clamp 一致）。"""
    plugin = main.Plugin()
    calls: list[int] = []

    class _FakeService:
        async def list_catalog(self, query, page, page_size, platform="", category="", sort=""):
            calls.append(page_size)
            return {
                "total": 0,
                "page": page,
                "page_size": page_size,
                "items": [],
                "platforms": [],
                "categories": [],
            }

    plugin.tianyi_service = _FakeService()
    result = asyncio.run(plugin.list_tianyi_catalog(payload={"page_size": 200, "page": 2}))
    assert result["status"] == "success", result
    assert calls == [100], f"page_size=200 应被收敛为 100，实际 {calls}"

    asyncio.run(plugin.list_tianyi_catalog(payload={"page_size": 30}))
    assert calls[-1] == 30, "合法 page_size 应原样透传"


# ---------------------------------------------------------------------------
# 2) ConfirmModal / showModal 统一英文翻译包装
# ---------------------------------------------------------------------------


def test_modal_translation_wrappers_exist_and_translate_all_modal_text(index_source: str) -> None:
    """统一包装必须覆盖标题/说明/按钮文案，并且只在英文模式翻译。"""
    wrapper_start = index_source.find("const MODAL_TRANSLATE_KEYS")
    assert wrapper_start != -1, "缺少 MODAL_TRANSLATE_KEYS 包装配置"
    wrapper_region = index_source[wrapper_start : index_source.find("const definePlugin", wrapper_start)]
    assert wrapper_region, "找不到 modal 翻译包装定义"

    for key in ("strTitle", "strDescription", "strOKButtonText", "strCancelButtonText", "strMiddleButtonText"):
        assert f'"{key}"' in wrapper_region, f"modal 翻译包装漏掉字段 {key}"
    assert 'getLanguage() !== "en"' in wrapper_region, "包装必须在非英文模式保持原始中文文案"
    assert "next[key] = translateString(next[key]);" in wrapper_region, "包装应调用 translateString 翻译字段"
    assert "function FdcConfirmModal(props)" in wrapper_region
    assert "useLanguage();" in wrapper_region, "FdcConfirmModal 应订阅语言切换"
    assert "SP_JSX.jsx(DFL.ConfirmModal, translateModalStrings(props))" in wrapper_region
    assert "function showFdcModal(content, close, options)" in wrapper_region
    assert "return DFL.showModal(content, close, translateModalStrings(options));" in wrapper_region


def test_no_direct_confirm_modal_or_show_modal_calls_remain(index_source: str) -> None:
    """所有 ConfirmModal / showModal 调用层都必须走翻译包装（仅包装内部可直接调用 DFL）。"""
    assert index_source.count("DFL.ConfirmModal") == 1, (
        "只允许 FdcConfirmModal 包装内部直接引用 DFL.ConfirmModal；其余调用必须走 FdcConfirmModal"
    )
    assert index_source.count("DFL.showModal(") == 1, (
        "只允许 showFdcModal 包装内部直接调用 DFL.showModal；其余调用必须走 showFdcModal"
    )
    confirm_uses = index_source.count("SP_JSX.jsx(FdcConfirmModal")
    show_uses = index_source.count("showFdcModal(") - 1  # 减去函数定义
    assert confirm_uses >= 25, f"FdcConfirmModal 调用点过少：{confirm_uses}"
    assert show_uses >= 35, f"showFdcModal 调用点过少：{show_uses}"


def test_common_confirm_dialogs_are_wrapped(index_source: str) -> None:
    """任务点名的常见确认框所在组件都必须使用 FdcConfirmModal。"""
    for component in (
        "SettingsPage",
        "Content",
        "TianyiToolsTab",
        "LibraryPage",
        "GameCommunitySection",
        "WebSaveVaultPanel",
        "GameSaveVaultSection",
        "GameLaunchProfileSection",
        "GameModSection",
    ):
        region = _slice_top_level(index_source, component)
        assert "FdcConfirmModal" in region, f"{component} 的确认框未走 FdcConfirmModal 翻译包装"
        assert "DFL.ConfirmModal" not in region, f"{component} 仍存在裸 DFL.ConfirmModal 调用"


# ---------------------------------------------------------------------------
# 3) 详情页区块错误边界
# ---------------------------------------------------------------------------


def test_detail_section_error_boundary_has_reset_and_fallback(index_source: str) -> None:
    """通用错误边界复用现有模式：捕获渲染异常、展示错误与重试按钮、可复位重试。"""
    boundary = _slice_top_level(index_source, "DetailSectionErrorBoundary")
    assert "extends SP_REACT.Component" in boundary
    assert "static getDerivedStateFromError(error)" in boundary
    assert "componentDidCatch(error, info)" in boundary
    assert "this.reset = () => this.setState({ error: null });" in boundary
    assert "children: \"重试\"" in boundary, "错误兜底必须提供重试按钮"
    assert '"data-fdc-i18n-skip": "1"' in boundary, "错误详情应跳过自动翻译（用户/内部错误文案）"
    assert "props.panel === false" in boundary, "应支持社区区块的纯标题布局"
    assert "props.outerClassName" in boundary, "应支持保留各区块原有外层 class"
    assert "errorLabel" in boundary and "区块加载失败：" in boundary
    assert "区块渲染失败" in boundary


def test_game_detail_sections_are_wrapped_in_error_boundaries(index_source: str) -> None:
    """GameCommunitySection / GameSaveVaultSection / GameLaunchProfileSection 各自被边界包裹。"""
    detail = _slice_top_level(index_source, "GameDetailModal")
    expectations = (
        ("GameCommunitySection", "玩家评价加载失败：", "fdc-detail-section fdc-community"),
        ("GameSaveVaultSection", "存档快照加载失败：", "fdc-detail-section fdc-save-vault"),
        ("GameLaunchProfileSection", "启动配置加载失败：", "fdc-detail-section fdc-launch-profile"),
    )
    for component, error_label, outer_class in expectations:
        pattern = (
            r"SP_JSX\.jsx\(DetailSectionErrorBoundary,\s*\{[^{}]*?children:\s*SP_JSX\.jsx\("
            + component
            + r"\b"
        )
        assert re.search(pattern, detail, re.S), (
            f"{component} 未被 DetailSectionErrorBoundary 包裹（children 应直接是该区块）"
        )
        assert error_label in detail, f"缺少 {component} 的错误兜底文案 {error_label!r}"
        assert outer_class in detail, f"错误兜底应保留 {component} 的外层布局 class {outer_class!r}"

    # Mod 区继续沿用既有 GameModSectionErrorBoundary。
    assert re.search(
        r"SP_JSX\.jsx\(GameModSectionErrorBoundary,\s*\{\s*children:\s*SP_JSX\.jsx\(GameModSection\b",
        detail,
    ), "Mod 区应继续由 GameModSectionErrorBoundary 包裹"

    # 所有详情区块引用都必须位于某个错误边界之后，不能裸渲染。
    for component in ("GameCommunitySection", "GameSaveVaultSection", "GameLaunchProfileSection", "GameModSection"):
        for match in re.finditer(r"SP_JSX\.jsx\(" + component + r"\b", detail):
            prefix = detail[max(0, match.start() - 400) : match.start()]
            assert "DetailSectionErrorBoundary" in prefix or "GameModSectionErrorBoundary" in prefix, (
                f"{component} 存在未包裹错误边界的渲染点"
            )
