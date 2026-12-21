"""独立市场 / 配置模态弹窗的关闭可达性契约（v0.58.29 真机修复）。

真机反馈：Mod 区「Steam 工坊」打开后无法关闭 —— 弹窗根 Focusable 是
`maxHeight:72vh; overflowY:auto` 的滚动容器（854x534 视口下 h=398 / scrollHeight=1302），
唯一「关闭」按钮在 y≈1226 的屏幕外底部；根 Focusable 没有 onCancel，B/返回/ESC 无响应。

v0.58.29 修复（最小改动）：
1. SteamWorkshopModal 根 Focusable 加 `onCancel: onClose` +
   `onCancelActionDescription: "关闭"`（B/返回可关）；
2. 顶部 header 行末尾加始终首屏可见的「关闭」按钮（marginLeft:auto，保留底部关闭），
   根容器 padding 顶部 44px，避免 Steam 40px 顶栏盖住 header；
3. window `keydown` Escape 兜底 → onClose（useEffect cleanup；INPUT/TEXTAREA/SELECT/
   contentEditable 内不拦截，避免影响输入法/文本框）；
4. 其它独立市场 / 配置 / 预览弹窗根 Focusable 同样补 onCancel（市场规模弹窗在忙碌时
   复用按钮的禁用语义；ModConfigEditor 复用 closeModal 的忙碌保护）。

v0.58.31 统一补齐（R5）：
5. 抽出 `useFdcModalEscape(rootRef, onClose)`：ownerDocument 优先 / window 兜底、输入框
   守卫、onClose 变化重挂与卸载 cleanup；Steam 工坊与其它 9 个市场/配置/预览模态都复用。
6. ModConfigEditor 增加首屏可见顶部「关闭」按钮（标题行末尾 + marginLeft:auto，根容器
   padding 顶部 44px 避开 Steam 顶栏），并复用 closeModal 的 busyRef 忙碌保护。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


def _slice_top_level(source: str, start_marker: str) -> str:
    """从顶层声明起点切到下一个顶层声明。"""
    start = source.find(start_marker)
    assert start != -1, f"src/index.tsx 中找不到 {start_marker!r}"
    rest = source[start + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.MULTILINE)
    end = len(source) if next_decl is None else start + 1 + next_decl.start()
    return source[start:end]


def _root_focusable(source: str, component: str) -> str:
    """返回某模态组件 return 语句里根 DFL.Focusable 的 props 片段（不含 children）。"""
    body = _slice_top_level(source, f"function {component}(")
    at = body.rfind("return (SP_JSX.jsx(DFL.Focusable")
    assert at != -1, f"{component} 缺少根 DFL.Focusable"
    root = body[at:]
    # 只要 props 段（到 children 之前），避免误命中正文里的 onCancel。
    head = root.split("children:", 1)[0]
    return head


# ---------------------------------------------------------------------------
# 1) Steam 工坊：根 Focusable 可 B/返回 关闭 + 顶部常驻关闭按钮
# ---------------------------------------------------------------------------


def test_steam_workshop_root_focusable_has_on_cancel(source: str) -> None:
    root = _root_focusable(source, "SteamWorkshopModal")
    assert 'className: "fdc-steam-workshop"' in root
    assert "onCancel: onClose" in root, "SteamWorkshopModal 根 Focusable 必须 onCancel 才可 B/返回 关闭"
    assert 'onCancelActionDescription: fdcUiText("关闭")' in root


def test_steam_workshop_has_always_visible_top_close(source: str) -> None:
    body = _slice_top_level(source, "function SteamWorkshopModal(")
    close_marker = 'className: "fdc-steam-workshop-close"'
    assert close_marker in body, "缺少顶部关闭按钮"
    assert (
        'SP_JSX.jsx(DFL.DialogButton, { className: "fdc-steam-workshop-close", '
        'onClick: onClose, style: { ...buttonStyle, marginLeft: "auto" }, children: "关闭" })'
    ) in body
    # 顶部关闭按钮必须在 toolbar / results / 底部 actions 之前（处于 header 行内）。
    top_at = body.index(close_marker)
    assert top_at < body.index('className: "fdc-steam-workshop-toolbar"'), "顶部关闭按钮不在 header 区域"
    assert top_at < body.index('className: "fdc-steam-workshop-actions"'), "顶部关闭按钮必须在底部 actions 之前"
    # 保留底部关闭（旧路径不回归）。
    assert 'SP_JSX.jsx(DFL.DialogButton, { onClick: onClose, style: buttonStyle, children: "关闭" })' in body
    # Steam 大屏顶栏高 40px：根容器顶部留 44px，header 与顶部关闭按钮才能首屏可见。
    assert 'padding: "44px 2px 10px"' in body, "需要顶部安全间距，否则 40px 顶栏会盖住 header/关闭按钮"
    # 顶部按钮在 header row（flexWrap）内：header 行包含 close 按钮 + Steam 工坊标签。
    header_start = body.index('SP_JSX.jsxs("div", { style: { display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }, children: [')
    assert header_start < top_at, "顶部关闭按钮应位于 header 行内"


def test_shared_escape_helper_has_owner_document_input_guard_and_cleanup(source: str) -> None:
    """统一 Escape 兜底 helper：真实 DOM 优先 ownerDocument、离线退回 window、输入框守卫、叠加栈、cleanup。"""
    body = _slice_top_level(source, "function useFdcModalEscape(")
    # 忙碌禁用取消时传 undefined → entry.onClose = null（不关闭但仍占住最上层）。
    assert 'entryRef.current.onClose = typeof onClose === "function" ? onClose : null;' in body
    assert 'if (!event || (event.key !== "Escape" && event.key !== "Esc"))' in body
    # 插件代码在 SharedJSContext 的 window，而真实键盘事件在 Steam 大屏 document 上：
    # 必须优先挂 rootRef.current.ownerDocument，同时保留 window 兜底（离线 harness 无 DOM）。
    assert 'rootRef.current && rootRef.current.ownerDocument' in body
    assert 'ownerDocument.addEventListener("keydown", onFdcModalKeyDown);' in body
    assert 'ownerDocument.removeEventListener("keydown", onFdcModalKeyDown);' in body
    assert 'window.addEventListener("keydown", onFdcModalKeyDown);' in body
    assert 'window.removeEventListener("keydown", onFdcModalKeyDown);' in body
    # 输入类元素内不拦截，避免影响输入法/TextField 编辑。
    assert 'if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT" || (target && target.isContentEditable))' in body
    assert 'event.preventDefault?.();' in body
    assert 'event.stopPropagation?.();' in body
    # 叠加弹窗：只有最上层（后挂载）的模态响应 Escape；同一事件只处理一次；卸载时出栈 + 注销监听。
    assert "fdcModalEscapeStack.push(entry);" in body
    assert "fdcModalEscapeStack[fdcModalEscapeStack.length - 1] !== entry" in body
    assert "event.__fdcEscapeHandled = true;" in body
    assert "if (index >= 0)\n                fdcModalEscapeStack.splice(index, 1);" in body
    assert "}, []);" in body, "Escape 注册 / 注销只在挂载 / 卸载发生，保证叠加顺序稳定"
    assert "const entryRef = SP_REACT.useRef(null);" in body
    assert "const fdcModalEscapeStack = [];" in source


def test_confirm_modal_blocks_underlying_escape(source: str) -> None:
    """宿主 ConfirmModal 挂载时占住最上层：底层编辑器 / 市场不会被 Escape 连关（避免丢编辑）。"""
    confirm = _slice_top_level(source, "function FdcConfirmModal(")
    assert "useFdcModalEscapeBlocker();" in confirm, "FdcConfirmModal 必须压入 Escape 阻挡项"
    blocker = _slice_top_level(source, "function useFdcModalEscapeBlocker(")
    assert "const blocker = { onClose: null };" in blocker
    assert "fdcModalEscapeStack.push(blocker);" in blocker
    assert "fdcModalEscapeStack.splice(index, 1);" in blocker


ESCAPE_HELPER_CALLS = {
    "SteamWorkshopModal": "useFdcModalEscape(rootRef, onClose);",
    "ThunderstoreInstallConfirmModal": "useFdcModalEscape(rootRef, installBusy ? undefined : onClose);",
    "ThunderstoreMarketModal": "useFdcModalEscape(rootRef, onClose);",
    "GamebananaMarketModal": "useFdcModalEscape(rootRef, onClose);",
    "NexusMarketModal": "useFdcModalEscape(rootRef, onClose);",
    "ModConfigEditorModal": "useFdcModalEscape(rootRef, closeModal);",
    "ShareGameProfileModal": "useFdcModalEscape(rootRef, submitting ? undefined : onClose);",
    "SharedProfilePreviewModal": "useFdcModalEscape(rootRef, submitting ? undefined : onClose);",
    "SaveVaultRestorePlanModal": "useFdcModalEscape(rootRef, onClose);",
    "CloudSaveRestoreConflictModal": "useFdcModalEscape(rootRef, onCancel);",
}


@pytest.mark.parametrize("component", sorted(ESCAPE_HELPER_CALLS))
def test_other_modals_escape_fallback_uses_shared_helper(source: str, component: str) -> None:
    """所有独立市场 / 配置 / 预览 modal 都注册 Escape 兜底（开启 / 关闭时用对应回调）。"""
    body = _slice_top_level(source, f"function {component}(")
    call = ESCAPE_HELPER_CALLS[component]
    assert call in body, f"{component} 缺少 {call}"
    # 注册发生在渲染根 Focusable 之前（hook 顺序稳定）。
    assert body.index(call) < body.index("return (SP_JSX.jsx(DFL.Focusable"), f"{component} 的 Escape effect 应在 return 之前"


def test_mod_config_editor_has_top_close_and_safe_area(source: str) -> None:
    """ModConfigEditor 首屏可见顶部关闭（标题行末尾）+ 顶部安全区；保留底部关闭。"""
    body = _slice_top_level(source, "function ModConfigEditorModal(")
    close_marker = 'className: "fdc-mod-config-editor-close"'
    assert close_marker in body, "缺少 ModConfigEditor 顶部关闭按钮"
    assert (
        'SP_JSX.jsx(DFL.DialogButton, { className: "fdc-mod-config-editor-close", '
        'onClick: closeModal, disabled: Boolean(busy), style: { ...buttonStyle, marginLeft: "auto" }, children: "关闭" })'
    ) in body, "顶部关闭需复用 closeModal 的 busyRef 保护，并靠右常驻标题行"
    top_at = body.index(close_marker)
    # 顶部关闭位于标题行内、内容输入区与底部操作之前（首屏即可见）。
    assert top_at < body.index('className: "fdc-mod-config-editor-field"'), "顶部关闭必须在内容输入区之前"
    assert top_at < body.index('className: "fdc-mod-config-editor-actions"'), "顶部关闭必须在底部 actions 之前"
    assert top_at < body.index('className: "fdc-mod-config-editor-load-error"'), "加载错误态也必须能首屏关闭"
    assert 'padding: "44px 2px 10px"' in body, "根容器需顶部 44px 安全间距，避免 40px 顶栏盖住顶部关闭"
    # 保留底部关闭（旧路径不回归）。
    assert 'SP_JSX.jsx(DFL.DialogButton, { className: "fdc-mod-config-close", onClick: closeModal, disabled: Boolean(busy), style: buttonStyle, children: "关闭" })' in body


# ---------------------------------------------------------------------------
# 2) 其它独立市场 / 配置 / 预览弹窗：根 Focusable 补 onCancel
# ---------------------------------------------------------------------------

OTHER_MODAL_ON_CANCEL = {
    "ThunderstoreInstallConfirmModal": (
        "onCancel: installBusy ? undefined : onClose",
        "关闭",
        "安装中禁用取消与底部取消按钮 disabled 语义一致",
    ),
    "ThunderstoreMarketModal": ("onCancel: onClose", "关闭", ""),
    "GamebananaMarketModal": ("onCancel: onClose", "关闭", ""),
    "NexusMarketModal": ("onCancel: onClose", "关闭", ""),
    "ModConfigEditorModal": (
        "onCancel: closeModal",
        "关闭",
        "复用 closeModal 的 busyRef 忙碌保护",
    ),
    "ShareGameProfileModal": (
        "onCancel: submitting ? undefined : onClose",
        "关闭",
        "提交中禁用取消",
    ),
    "SharedProfilePreviewModal": (
        "onCancel: submitting ? undefined : onClose",
        "关闭",
        "应用配置中禁用取消",
    ),
    "SaveVaultRestorePlanModal": ("onCancel: onClose", "关闭", ""),
    "CloudSaveRestoreConflictModal": ("onCancel: onCancel", "取消", ""),
}


@pytest.mark.parametrize("component", sorted(OTHER_MODAL_ON_CANCEL))
def test_other_modals_root_focusable_has_on_cancel(source: str, component: str) -> None:
    needle, description, _extra = OTHER_MODAL_ON_CANCEL[component]
    root = _root_focusable(source, component)
    assert needle in root, f"{component} 根 Focusable 缺少 {needle}"
    assert f'onCancelActionDescription: fdcUiText("{description}")' in root


def test_footer_action_descriptions_are_language_gated(source: str) -> None:
    """Deck 底部按键提示（onCancel/onOKActionDescription）不在 data-fdc-i18n 根节点内。

    i18n 的 DOM 扫描只翻译 ``[data-fdc-i18n]`` 子树；FooterLegend 由 Steam 大屏
    全局渲染。若这里直接写中文字面量，英文模式底部仍会显示「B 关闭 / A 选择」。
    所有 action description 必须经过 fdcUiText()（仅 en 模式查词典，zh 原样返回）。
    """
    for match in re.finditer(
        r"on(?:Cancel|OK|Secondary|Options|Menu)ActionDescription\s*:\s*([^,}\n]+)",
        source,
    ):
        expr = match.group(1).strip()
        assert expr.startswith('fdcUiText("') and expr.endswith('")'), (
            "on*ActionDescription 必须用 fdcUiText() 做语言门控，避免英文模式底部提示残留中文: "
            f"{expr}"
        )
    assert 'function fdcUiText(value) {\n    return getLanguage() === "en" ? translateString(value) : value;\n}' in source


def test_all_modal_components_with_close_reachable_are_covered(source: str) -> None:
    """防止以后新增模态又忘 onCancel：市场/配置相关 Modal 函数必须出现在清单中。"""
    names = set(re.findall(r"^function ([A-Za-z0-9_]*Modal)\(", source, re.MULTILINE))
    for expected in (
        "SteamWorkshopModal",
        "ThunderstoreMarketModal",
        "GamebananaMarketModal",
        "NexusMarketModal",
        "ModConfigEditorModal",
        "ThunderstoreInstallConfirmModal",
    ):
        assert expected in names, f"缺少模态组件 {expected}"
    # 独立市场/配置模态（非 FdcConfirmModal）必须在根 Focusable 有 onCancel。
    for component in (
        "SteamWorkshopModal",
        "ThunderstoreMarketModal",
        "GamebananaMarketModal",
        "NexusMarketModal",
        "ModConfigEditorModal",
        "ThunderstoreInstallConfirmModal",
        "ShareGameProfileModal",
        "SharedProfilePreviewModal",
        "SaveVaultRestorePlanModal",
        "CloudSaveRestoreConflictModal",
    ):
        root = _root_focusable(source, component)
        assert "onCancel:" in root, f"{component} 根 Focusable 缺 onCancel"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([str(Path(__file__))]))
