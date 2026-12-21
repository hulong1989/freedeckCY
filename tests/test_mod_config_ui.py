"""Mod 配置文件编辑器 + Mod 自动更新检查前端契约测试。

两层验证：

1. 静态源码契约（纯文本，不启动 Node）：4 个配置 callable 接线、自动检查的
   ref/TTL/seq 守卫与静默失败、编辑器的 Focusable/textarea/确认弹窗/i18n-skip、
   Nexus 下载直链文案与页面链接拒绝、Profile/加载器/更新等既有功能保留。
2. 行为 harness（``tests/ui/mod_config_harness.cjs``，Node 子进程）：把
   ``src/index.tsx`` 转成 CommonJS，用最小 React hooks runtime + mock DFL/api
   真正渲染 ``GameModSection`` / ``ModConfigEditorModal``，覆盖列表/空态/编辑
   保存/JSON 错误/恢复备份/自动检查一次/失败静默/手动刷新/Nexus 提示。

Node / TypeScript 不可用时行为 harness 自动 skip；静态契约始终可跑。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
I18N_EN = REPO_ROOT / "src" / "i18n.en.ts"
HARNESS = REPO_ROOT / "tests" / "ui" / "mod_config_harness.cjs"


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def en_source() -> str:
    assert I18N_EN.is_file(), f"缺少英文字典 {I18N_EN}"
    return I18N_EN.read_text(encoding="utf-8")


def _slice_top_level(source: str, start_marker: str) -> str:
    """从顶层声明起点切到下一个顶层声明。"""
    start = source.find(start_marker)
    assert start != -1, f"src/index.tsx 中找不到 {start_marker!r}"
    rest = source[start + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.MULTILINE)
    end = len(source) if next_decl is None else start + 1 + next_decl.start()
    return source[start:end]


@pytest.fixture(scope="session")
def game_mod(source: str) -> str:
    """GameModSection 函数体（含所有新增回调 / 渲染分支）。"""
    return _slice_top_level(source, "function GameModSection(")


@pytest.fixture(scope="session")
def editor_modal(source: str) -> str:
    """ModConfigEditorModal 组件体。"""
    return _slice_top_level(source, "function ModConfigEditorModal(")


def _has_en_key(en_source: str, key: str) -> bool:
    encoded = json.dumps(key, ensure_ascii=False)
    return f"{encoded}:" in en_source or f"{encoded} :" in en_source


def _find_node() -> str | None:
    candidates = []
    which = shutil.which("node")
    if which:
        candidates.append(which)
    candidates.extend(["/usr/local/bin/node", "/opt/homebrew/bin/node"])
    try:
        candidates.extend(str(p) for p in Path.home().glob(".dsh/dsh-runtimes/*/dependencies/node/bin/node"))
    except OSError:
        pass
    for candidate in candidates:
        path = Path(candidate)
        if path.is_file() and os.access(str(path), os.X_OK):
            return str(path)
    return None


def _typescript_available() -> bool:
    candidates = [REPO_ROOT / "node_modules" / "typescript"]
    pnpm_dir = REPO_ROOT / "node_modules" / ".pnpm"
    if pnpm_dir.is_dir():
        candidates.extend(p / "node_modules" / "typescript" for p in pnpm_dir.iterdir() if p.name.startswith("typescript@"))
    candidates.extend([Path("/tmp/fdc-build/node_modules/typescript"), Path("/private/tmp/fdc-build/node_modules/typescript")])
    for candidate in candidates:
        if (candidate / "lib" / "typescript.js").is_file() or (candidate / "package.json").is_file():
            return True
    return False


NODE = _find_node()


# ---------------------------------------------------------------------------
# 1) callable 接线
# ---------------------------------------------------------------------------


def test_mod_config_callables_are_wired(source: str, game_mod: str, editor_modal: str) -> None:
    for name in (
        "list_tianyi_game_mod_configs",
        "read_tianyi_game_mod_config",
        "save_tianyi_game_mod_config",
        "restore_tianyi_game_mod_config_backup",
    ):
        assert f'callable("{name}")' in source, f"缺少 callable {name}"
    assert "listTianyiGameModConfigs" in game_mod
    for fn in ("readTianyiGameModConfig", "saveTianyiGameModConfig", "restoreTianyiGameModConfigBackup"):
        assert fn in editor_modal, f"ModConfigEditorModal 未引用 {fn}"
    assert "listTianyiGameModConfigs({ game_id: gameId })" in game_mod
    assert "readTianyiGameModConfig({ game_id: gameId, config_id: configId })" in editor_modal
    assert "saveTianyiGameModConfig({ game_id: gameId, config_id: configId, text: text })" in editor_modal
    assert "restoreTianyiGameModConfigBackup(payload)" in editor_modal


def test_config_editor_payloads_match_backend_contract(editor_modal: str) -> None:
    # read / save / restore 的 payload 字段与后端契约一致。
    assert "const payload = { game_id: gameId, config_id: configId };" in editor_modal
    assert "if (backupId)\n                payload.backup_id = backupId;" in editor_modal
    assert 'if (!result || result.status !== "success")' in editor_modal
    assert "result.data.backups" not in editor_modal  # 统一走 normalizeGameModConfigRead
    assert "normalizeGameModConfigRead(result.data)" in editor_modal


# ---------------------------------------------------------------------------
# 2) 自动更新检查
# ---------------------------------------------------------------------------


def test_auto_update_check_constants_and_session_state(source: str, game_mod: str) -> None:
    assert "const MOD_UPDATE_AUTO_CHECK_INTERVAL_MS = 5 * 60 * 1000;" in source
    assert 'const modUpdateAutoCheckSession = { gameId: "", checkedAt: 0 };' in source
    for token in ("modUpdateAutoCheckRef", "modUpdateSeqRef", "modSectionMountedRef", "modSectionGameRef", "modSectionInstalledRef"):
        assert token in game_mod, f"缺少自动检查守卫 {token}"
    assert "modUpdateAutoCheckSession.gameId = requestGameId;" in game_mod
    assert "modUpdateAutoCheckSession.checkedAt = Date.now();" in game_mod
    assert "Date.now() - lastCheckedAt < MOD_UPDATE_AUTO_CHECK_INTERVAL_MS" in game_mod
    assert 'setModAutoCheckState("checking")' in game_mod
    assert 'setModAutoCheckState("checked")' in game_mod


def test_auto_update_check_effect_is_guarded_and_silent(game_mod: str) -> None:
    deps_match = re.search(r"\}, \[data, gameId, installed, loading, refreshModUpdates\]\);", game_mod)
    assert deps_match, "找不到自动检查 useEffect 的依赖数组"
    effect_start = game_mod.rfind("SP_REACT.useEffect(() => {", 0, deps_match.start())
    assert effect_start != -1, "自动检查逻辑不在 useEffect 内"
    effect = game_mod[effect_start : deps_match.end()]

    assert "modUpdateAutoCheckRef.current" in effect, "自动检查必须用 ref 防止重复触发"
    assert "void refreshModUpdates(false);" in effect, "自动检查走静默分支 refreshModUpdates(false)"
    assert "if (loading && !data)\n            return;" in effect, "等待 Mod 列表首次加载结束"
    assert "MOD_UPDATE_AUTO_CHECK_INTERVAL_MS" in effect
    assert 'setModAutoCheckState("checked")' in effect  # TTL 内跳过也显示已检查
    assert "toastError" not in effect, "自动检查 effect 不得 toast 错误"
    assert "setModUpdatesError" not in effect, "自动检查 effect 不得写错误状态"
    assert "updateMod(" not in effect and "doUpdateOneMod" not in effect and "doUpdateAllMods" not in effect, "自动检查不得自动更新 Mod"

    # refreshModUpdates 内部：成功才写结果、失败按 manual 分流；自动分支不 toast / 不写错误。
    refresh_start = game_mod.find("const refreshModUpdates = SP_REACT.useCallback(async (manual) => {")
    assert refresh_start != -1, "找不到 refreshModUpdates"
    refresh_end = game_mod.find("\n    const doUpdateOneMod = SP_REACT.useCallback", refresh_start)
    assert refresh_end != -1, "找不到 refreshModUpdates 结束位置"
    refresh = game_mod[refresh_start:refresh_end]
    assert "if (!isCurrentModSectionRequest(modUpdateSeqRef, requestSeq, requestGameId))" in refresh, (
        "refreshModUpdates 必须用统一守卫（挂载 + 游戏 + 安装态 + 序号）丢弃旧响应"
    )
    assert "modUpdateSeqRef.current = requestSeq;" in refresh
    assert "if (manual) {" in refresh
    assert "toastError(err);" in refresh
    assert "自动检查失败保持静默" in refresh
    assert "modUpdateCheckRef.current = false;" in refresh
    assert "setModUpdatesLoading(false);" in refresh
    # 失败静默分支（catch 的 else）里不能出现 error 状态赋值 / toast。
    catch_text = refresh[refresh.rfind("catch (err) {"):]
    assert "toastError(err);" in catch_text
    auto_catch = catch_text.split("else {", 1)[1]
    assert "setModUpdatesError" not in auto_catch
    assert "toastError" not in auto_catch


def test_auto_check_light_status_and_existing_update_summary(game_mod: str) -> None:
    assert 'className: "fdc-mod-auto-check-state"' in game_mod
    assert "modAutoCheckState === \"checking\"" in game_mod
    assert "modAutoCheckState === \"checked\"" in game_mod
    assert 'children: "已检查"' in game_mod
    assert 'children: "检查中..."' in game_mod
    # 自动检查结果沿用现有 summary / badge 状态，不另建一套。
    assert "summary.updatable > 0" in game_mod
    assert "modUpdatableCount" in game_mod
    assert 'children: "可更新"' in game_mod


def test_manual_update_check_remains_available(source: str, game_mod: str) -> None:
    # 手动「检查更新」和错误行重试仍强制调用 refreshModUpdates(true)。
    assert game_mod.count("refreshModUpdates(true)") >= 2
    assert "checkModUpdates({ game_id: gameId })" in game_mod
    assert 'callable("check_mod_updates")' in source
    assert "modUpdatesLoading ? \"检查中...\" : \"检查更新\"" in game_mod


def test_game_switch_resets_auto_check_state(game_mod: str) -> None:
    """R4：游戏切换 / 安装态变化先作废旧请求并重置状态，且声明在自动加载 effect 之前。"""
    assert "modUpdateAutoCheckRef.current = false;" in game_mod
    assert "modUpdateSeqRef.current += 1;" in game_mod
    assert "modSectionGameRef.current = gameId;" in game_mod
    assert "modSectionInstalledRef.current = Boolean(installed);" in game_mod
    assert "modSectionMountedRef.current = false;" in game_mod
    assert "setModAutoCheckState(\"\");" in game_mod
    reset_at = game_mod.index("// 游戏切换 / 安装态变化（v0.58.31）")
    load_effect_at = game_mod.index("SP_REACT.useEffect(() => {\n        void load();\n    }, [load]);")
    assert reset_at < load_effect_at, "重置 / 失效 effect 必须先于自动加载 effect 声明（先作废旧请求，再发新请求）"
    assert "}, [gameId, installed]);" in game_mod[reset_at:load_effect_at]


def test_game_mod_loaders_use_unified_request_guard(game_mod: str) -> None:
    """R4：所有 Mod 区 loader 都按「序号 + 挂载 + 游戏 + 安装态」丢弃迟到旧响应。"""
    for token in (
        "const modSectionMountedRef = SP_REACT.useRef(true);",
        "const modSectionGameRef = SP_REACT.useRef(gameId);",
        "const modSectionInstalledRef = SP_REACT.useRef(Boolean(installed));",
        "const isCurrentModSectionRequest = (seqRef, requestSeq, requestGameId) => modSectionMountedRef.current",
    ):
        assert token in game_mod, f"缺少统一请求守卫 {token}"
    assert "&& modSectionInstalledRef.current" in game_mod
    assert "&& modSectionGameRef.current === requestGameId" in game_mod
    assert "&& seqRef.current === requestSeq;" in game_mod
    for ref in (
        "modListSeqRef",
        "modLoaderSeqRef",
        "modDepsSeqRef",
        "modGameUpdateSeqRef",
        "modBackupsSeqRef",
        "modNativeSeqRef",
        "modConfigsSeqRef",
        "modUpdateSeqRef",
    ):
        assert f"const {ref} = SP_REACT.useRef(0);" in game_mod, f"缺少请求序号 {ref}"
        assert f"isCurrentModSectionRequest({ref}, requestSeq, requestGameId)" in game_mod, (
            f"{ref} 未使用统一守卫校验旧响应"
        )
    # 每个 loader 都捕获请求快照（requestSeq + requestGameId），且 success / catch / finally 都校验。
    for marker in (
        "const load = SP_REACT.useCallback",
        "const loadModConfigs = SP_REACT.useCallback",
        "const loadLoader = SP_REACT.useCallback",
        "const loadDependencies = SP_REACT.useCallback",
        "const refreshGameModUpdate = SP_REACT.useCallback",
        "const loadBackups = SP_REACT.useCallback",
        "const loadNativeMods = SP_REACT.useCallback",
    ):
        start = game_mod.index(marker)
        next_callback = game_mod.find("SP_REACT.useCallback", start + len(marker))
        body = game_mod[start : next_callback if next_callback != -1 else len(game_mod)]
        assert "isCurrentModSectionRequest(" in body, f"{marker} 缺少旧响应守卫"
        assert "const requestSeq = " in body and "const requestGameId = gameId;" in body, (
            f"{marker} 未捕获请求快照"
        )
        assert body.count("isCurrentModSectionRequest(") >= 3, f"{marker} success / catch / finally 都需校验"
    # 未安装 / 切游戏 / 卸载：失效在飞请求、卸载后不再 setState。
    assert "modListSeqRef.current += 1;" in game_mod
    assert "modConfigsSeqRef.current += 1;" in game_mod
    assert "modSectionMountedRef.current = false;" in game_mod


# ---------------------------------------------------------------------------
# 2.5) v0.58.28 真机修复：未安装游戏时 Mod 列表 / Mod 配置不请求、只显示友好提示
# ---------------------------------------------------------------------------


def test_mod_section_skips_requests_when_game_not_installed(game_mod: str) -> None:
    """未安装时不能把后端的「游戏未安装」当错误展示（不显示红色读取失败 + 重试）。

    - loading 初始态带 installed，未安装不闪「读取 Mod 列表中...」；
    - load() / loadModConfigs() / toggleModConfigs / refreshModConfigs 全部安装门控；
    - 未安装时「Mod 配置文件」区只显示黄色友好提示（隐藏展开按钮），安装后才恢复；
    - 未安装时不显示「还没有 Mod」空态（profile 区的「还没有 Mod 配置」不属于此列）。
    """
    assert "const [loading, setLoading] = SP_REACT.useState(Boolean(gameId) && Boolean(installed));" in game_mod
    assert (
        'if (!gameId || !installed) {\n'
        '            modListSeqRef.current += 1;\n'
        '            setLoading(false);\n'
        '            setError("");\n'
        '            setData(null);\n'
        '            return;\n'
        '        }'
    ) in game_mod, "Mod 列表 load() 未安装时必须在请求前 early return，并作废在飞旧请求"
    assert (
        'if (!gameId || !installed) {\n'
        '            modConfigsSeqRef.current += 1;\n'
        '            setModConfigsLoading(false);\n'
        '            setModConfigsError("");\n'
        '            setModConfigsData(null);\n'
        '            modConfigsDataRef.current = null;\n'
        '            return;\n'
        '        }'
    ) in game_mod, "Mod 配置 loadModConfigs() 未安装时必须在请求前 early return，并作废在飞旧请求"
    assert (
        'const toggleModConfigs = SP_REACT.useCallback(() => {\n'
        '        if (!gameId || !installed)\n'
        '            return;'
    ) in game_mod, "未安装时展开 Mod 配置必须 no-op"
    assert (
        'const refreshModConfigs = SP_REACT.useCallback(() => {\n'
        '        if (!gameId || !installed)\n'
        '            return;'
    ) in game_mod, "未安装时刷新 Mod 配置必须 no-op"
    assert "}, [gameId, installed]);" in game_mod, "load / loadModConfigs 依赖需带 installed（安装后重查）"
    assert 'children: "游戏未安装，安装后才能查看或编辑 Mod 配置文件。"' in game_mod
    assert '"game_mod_config_not_installed"' in game_mod
    assert "modConfigRows.push" in game_mod and game_mod.index("if (!installed) {") < game_mod.index("game_mod_config_not_installed")
    assert "if (!loading && !error && gameId && installed && mods.length === 0)" in game_mod, (
        "未安装游戏不应显示「还没有 Mod」空态"
    )
    # 已安装时的错误 / 重试 / 展开路径保持不变。
    assert "读取 Mod 配置文件列表失败：" in game_mod
    assert "onClick: () => void loadModConfigs()" in game_mod
    assert 'children: "正在读取 Mod 配置文件列表..."' in game_mod
    assert "onClick: toggleModConfigs" in game_mod


# ---------------------------------------------------------------------------
# 3) 既有 TDZ 回归：canManage 必须在依赖数组求值之前声明
# ---------------------------------------------------------------------------


def test_can_manage_is_declared_before_use_callback_deps(game_mod: str) -> None:
    """回归：doUpdateOneMod/doUpdateAllMods 的 useCallback 依赖数组立即求值，
    ``canManage`` 若在后方声明会让整个 GameModSection 渲染直接 ReferenceError。"""
    declaration = game_mod.find("const canManage = Boolean(gameId) && Boolean(installed);")
    assert declaration != -1
    first_dep = game_mod.find("}, [canManage, gameId, load]);")
    assert first_dep != -1 and declaration < first_dep, "canManage 必须在 useCallback 依赖数组之前声明"
    assert game_mod.count("const canManage =") == 1, "canManage 只能声明一次"


# ---------------------------------------------------------------------------
# 4) Mod 配置文件列表 + 编辑器 UI 契约
# ---------------------------------------------------------------------------


def test_mod_config_panel_and_list_contract(game_mod: str) -> None:
    assert 'title: "Mod 配置文件"' in game_mod, "新增折叠区标题应为 Mod 配置文件（旧 Profile 区仍叫 Mod 配置）"
    assert 'title: "Mod 配置"' in game_mod, "旧 Profile 区标题和功能需保留"
    assert "把当前 Mod 启用状态与优先级保存为配置，随时切换；应用配置会覆盖当前启用状态。" in game_mod
    assert 'className: "fdc-mod-config-toggle"' in game_mod
    assert 'children: modConfigsOpen ? "收起 Mod 配置文件" : "展开 Mod 配置文件"' in game_mod
    assert 'className: "fdc-mod-config-refresh"' in game_mod
    assert "onClick: refreshModConfigs" in game_mod
    assert "首次展开才读取列表" in game_mod
    assert "if (!modConfigsDataRef.current && !modConfigsLoading)\n            void loadModConfigs();" in game_mod
    assert "if (modConfigsLoading && !modConfigsData)" in game_mod
    assert 'children: "正在读取 Mod 配置文件列表..."' in game_mod
    assert "读取 Mod 配置文件列表失败：" in game_mod
    assert "onClick: () => void loadModConfigs()" in game_mod  # 错误重试
    assert "modConfigWarnings.join" in game_mod
    assert 'children: "未发现可编辑配置（BepInEx/config、SMAPI Mods/*/config.json、MelonLoader Preferences 等）。"' in game_mod
    assert "modConfigsLoading ? \"刷新中...\" : \"刷新\"" in game_mod
    # 列表项字段：名称 / 相对路径 / 格式 / 大小 / 作用域 / 备份数 / 编辑仅 editable。
    for token in ("相对路径：", "格式：", "大小：", "作用域：", "备份数：", "修改时间："):
        assert token in game_mod, f"配置列表缺少字段标签 {token}"
    assert "gameModConfigFormatLabel(config.format)" in game_mod
    assert "formatBytesText(config.size_bytes)" in game_mod
    assert 'children: "全局"' in game_mod
    assert "config.mod_name || config.mod_id" in game_mod
    assert "String(config.backup_count)" in game_mod
    assert 'children: "只读"' in game_mod
    assert 'className: "fdc-mod-config-edit"' in game_mod
    assert "config.editable ?" in game_mod
    assert "if (!gameId || !config || !config.id || config.editable === false)" in game_mod
    # 用户路径 / 配置文本跳过 i18n 扫描。
    assert '"data-fdc-i18n-skip": "1"' in game_mod
    assert 'children: config.path || "-"' in game_mod
    # 同一条 warning / 空态：空态只在列表为空且无 loading/error 时出现一次。
    assert "modConfigItems.length === 0 && !modConfigsError && !modConfigsLoading" in game_mod
    # 刷新 / 保存后刷新列表（onSaved）。
    assert "onSaved: () => {\n                    void loadModConfigs();\n                }" in game_mod
    assert 'strTitle: "Mod 配置编辑器"' in game_mod
    assert "bNeverPopOut: true" in game_mod


def test_mod_config_editor_contract(source: str, game_mod: str, editor_modal: str) -> None:
    assert "function ModConfigEditorModal(props)" in source
    assert "function fdcUiText(value)" in source, '运行期状态文案需要语言感知 helper'
    assert 'getLanguage() === "en" ? translateString(value) : value' in source
    assert "useI18nRoot(rootRef);" in editor_modal
    assert '"data-fdc-i18n": "1"' in editor_modal
    assert 'className: "fdc-mod-config-editor"' in editor_modal
    # 名称/路径/格式/大小 + 作用域 + 备份数。
    for token in ("路径：", "格式：", "大小：", "作用域：", "备份数：", "最新备份："):
        assert token in editor_modal, f"编辑器缺少 {token}"
    assert "editorConfig.name || baseConfig.name || configId" in editor_modal
    assert "editorConfig.path || baseConfig.path" in editor_modal
    assert "gameModConfigFormatLabel(editorConfig.format || baseConfig.format)" in editor_modal
    assert "formatBytesText(editorConfig.size_bytes" in editor_modal
    assert "scopeName" in editor_modal and 'children: "全局"' in editor_modal
    # 多行 textarea：原生控件、Focusable 包装、换行保留、内部滚动、禁用态、skip。
    assert 'SP_JSX.jsx("textarea", { ref: textareaRef, className: "fdc-mod-config-textarea", "data-fdc-i18n-skip": "1", "aria-label": fdcUiText("配置内容")' in editor_modal
    assert "value: text" in editor_modal
    assert "disabled: textareaDisabled, readOnly: textareaDisabled" in editor_modal
    assert "onChange: onTextChange" in editor_modal
    assert 'wrap: "off"' in editor_modal
    assert 'whiteSpace: "pre"' in editor_modal
    assert 'overflowY: "auto"' in editor_modal
    assert 'maxHeight: "42vh"' in editor_modal
    assert 'minHeight: "220px"' in editor_modal
    assert 'className: "fdc-mod-config-editor-field", onClick: focusTextarea, onActivate: focusTextarea' in editor_modal
    assert "textareaRef.current?.focus?.()" in editor_modal
    assert "const textareaDisabled = Boolean(busy) || loading;" in editor_modal
    # 加载 / 错误 / 重试。
    assert 'children: "正在读取配置内容..."' in editor_modal
    assert "读取配置内容失败：" in editor_modal
    assert 'className: "fdc-mod-config-retry"' in editor_modal
    assert 'children: loading ? "刷新中..." : "重试"' in editor_modal
    # 保存前 ConfirmModal + 持久提示。
    assert "保存会写入游戏目录并先自动备份；不会自动应用或重启游戏。" in editor_modal
    assert 'strTitle: "确认保存 Mod 配置？"' in editor_modal
    assert 'strOKButtonText: "保存"' in editor_modal
    assert "onOK: () => {\n                void doSave();\n            }" in editor_modal
    # 保存前提示必须在确认框文案里，且不自动应用/重启。
    assert "saveTianyiGameModConfig({ game_id: gameId, config_id: configId, text: text })" in editor_modal
    # JSON 校验错误内联显示，不 toast。
    assert 'setActionError(fdcUiText("保存失败：") + errorText(err))' in editor_modal
    assert "toastError" not in editor_modal, "编辑器错误应内联，不 toast"
    assert 'className: "fdc-mod-config-editor-error"' in editor_modal
    assert "data-fdc-i18n-skip" in editor_modal.split('className: "fdc-mod-config-editor-error"', 1)[1][:160]
    # 保存成功：更新列表 / 备份数 / 重新读取。
    assert 'fdcUiText("已保存配置")' in editor_modal
    assert "await loadConfig(true);" in editor_modal
    assert "if (typeof props?.onSaved === \"function\")\n                    props.onSaved();" in editor_modal
    assert 'children: "未保存的修改"' in editor_modal
    # 恢复最新备份：仅在有备份时显示、确认、调用 restore、成功后刷新。
    assert "backupCount > 0 ?" in editor_modal
    assert 'className: "fdc-mod-config-restore"' in editor_modal
    assert 'children: busy === "restore" ? "恢复中..." : "恢复最新备份"' in editor_modal
    assert 'strTitle: "确认恢复最新备份？"' in editor_modal
    assert 'strOKButtonText: "恢复"' in editor_modal
    assert "将用最新备份覆盖当前配置文件，并在恢复前自动备份当前内容；不会自动应用或重启游戏。" in editor_modal
    assert "onOK: () => {\n                void doRestoreLatest(latest);\n            }" in editor_modal
    assert 'fdcUiText("已恢复最新备份")' in editor_modal
    assert "backup_id = backupId" in editor_modal
    assert "data.backups !== undefined ? data.backups : data.items" not in editor_modal  # 在 normalizer 中
    # 关闭 / 取消。
    assert 'className: "fdc-mod-config-close"' in editor_modal
    assert 'children: "关闭"' in editor_modal
    assert 'strCancelButtonText: "取消"' in editor_modal
    assert "if (busyRef.current)\n            return;" in editor_modal
    # 长文本读取：保留服务端原文（不做 trim），并支持 seq / unmount 防串台。
    assert "readSeqRef.current !== requestSeq" in editor_modal
    assert "mountedRef.current = false;" in editor_modal
    assert "typeof rawConfig.text === \"string\"" in source


def test_editor_helpers_and_normalizers(source: str, game_mod: str, editor_modal: str) -> None:
    for fn in (
        "normalizeGameModConfigWarnings",
        "normalizeGameModConfigItem",
        "normalizeGameModConfigBackupEntry",
        "normalizeGameModConfigBackups",
        "normalizeGameModConfigList",
        "normalizeGameModConfigRead",
        "gameModConfigFormatLabel",
    ):
        assert f"function {fn}(" in source, f"缺少 {fn}"
    # 备份按 created_at 最新在前；恢复默认取最新。
    assert "gameModConfigBackupTimeValue(right) - gameModConfigBackupTimeValue(left)" in source
    assert "const latest = backups.length > 0 ? backups[0] : null;" in editor_modal
    # scope=mod 才是 Mod 作用域，其余（game/global）按全局展示。
    assert 'rawScope === "mod"' in source
    assert 'scope: isModScope ? "mod" : "global"' in source


# ---------------------------------------------------------------------------
# 5) URL 安装的 Nexus 文案 / 识别 / 校验
# ---------------------------------------------------------------------------


def test_nexus_download_copy_and_kind_detection(source: str, game_mod: str) -> None:
    assert "function gameModIsNexusUrl(rawUrl)" in source
    assert "function gameModUrlIsArchivePath(pathname)" in source
    assert 'return "Nexus 下载直链（压缩包）";' in source
    assert "*.nexusmods.com" in source and "*.nexus-cdn.com" in source
    # 三处 URL 提示（确认框 / TextField 描述 / 面板 hint）都补上 Nexus 下载直链。
    assert source.count("Nexus 下载直链（压缩包）") >= 5
    assert "仅支持 https 的 Thunderstore 页面链接、GameBanana 下载链接、Nexus 下载直链（压缩包）或直链 zip；不会自动搜索或抓取。" in game_mod
    assert "仅支持 https 的 Thunderstore 页面链接、GameBanana 下载链接、Nexus 下载直链（压缩包）或直链 zip；不会自动搜索或抓取，请只安装可信来源。" in game_mod
    assert "仅支持 https 的 Thunderstore 页面链接、GameBanana 下载链接、Nexus 下载直链（压缩包）或直链 zip；请只安装可信来源。" in source
    # Thunderstore / GameBanana / 直链 zip 旧识别分支保留。
    assert 'return "Thunderstore 页面";' in source
    assert 'return "GameBanana 下载链接";' in source
    assert 'return "直链 zip";' in source
    # 原有 https 校验保留；Nexus 仅接受压缩包直链，页面链接被拒绝。
    validate = _slice_top_level(source, "function validateGameModSourceUrl(rawValue) {")
    assert "if (!/^https:\\/\\//i.test(value))" in validate
    assert "仅支持 https 链接（例如 https://thunderstore.io/package/...）" in validate
    assert "parsed.protocol !== \"https:\" || !parsed.hostname" in validate
    assert "gameModIsNexusUrl(value) && !gameModUrlIsArchivePath(parsed.pathname)" in validate
    assert "Nexus 页面链接不支持，请使用 Nexus 下载直链（压缩包）" in validate
    # 页面 URL 不在 gameModUrlKindText 中返回标签（仅 host 判断 + 压缩包后缀判断）。
    kind = _slice_top_level(source, "function gameModUrlKindText(rawUrl) {")
    assert "gameModIsNexusUrl(text) && gameModUrlIsArchivePath(pathname)" in kind
    assert 'return "Nexus 下载直链（压缩包）";' in kind
    assert "mods/" not in kind and "tab=files" not in kind


# ---------------------------------------------------------------------------
# 6) i18n 新词条 + 既有 Mod 功能保留
# ---------------------------------------------------------------------------


ESSENTIAL_EN_KEYS = [
    "Mod 配置文件",
    "Mod 配置编辑器",
    "Nexus 下载直链（压缩包）",
    "Nexus 页面链接不支持，请使用 Nexus 下载直链（压缩包）",
    "未发现可编辑配置（BepInEx/config、SMAPI Mods/*/config.json、MelonLoader Preferences 等）。",
    "正在读取 Mod 配置文件列表...",
    "读取 Mod 配置文件列表失败：",
    "保存",
    "编辑",
    "全局",
    "只读",
    "作用域：",
    "备份数：",
    "相对路径：",
    "修改时间：",
    "展开 Mod 配置文件",
    "收起 Mod 配置文件",
    "已检查",
    "检查中...",
    "保存会写入游戏目录并先自动备份；不会自动应用或重启游戏。",
    "将用最新备份覆盖当前配置文件，并在恢复前自动备份当前内容；不会自动应用或重启游戏。",
    "确认保存 Mod 配置？",
    "确认恢复最新备份？",
    "恢复最新备份",
    "已保存配置",
    "已恢复最新备份",
    "未保存的修改",
    "正在读取配置内容...",
    "读取配置内容失败：",
    "配置内容",
    "保存失败：",
    "恢复失败：",
    "最新备份：",
    "点击文本框后可编辑；保存前会再次确认。",
]


def test_new_ui_strings_have_english_dictionary_entries(en_source: str) -> None:
    missing = [key for key in ESSENTIAL_EN_KEYS if not _has_en_key(en_source, key)]
    assert not missing, "i18n.en.ts 缺少新界面词条：\n" + "\n".join(f"  {key!r}" for key in missing)
    # 新增英文值不能是空串 / 原样中文 / 明显漏译。
    for key in ESSENTIAL_EN_KEYS:
        if key in ("路径：", "格式：", "大小：", "检查中..."):
            continue  # 既有词条（EN_MISSING / EN_BASE 跨表），保持原值
        match = re.search(rf"{re.escape(json.dumps(key, ensure_ascii=False))}\s*:\s*\"((?:[^\"\\]|\\.)*)\"", en_source)
        assert match, f"无法解析英文词条 {key!r}"
        value = match.group(1)
        assert value.strip(), f"{key!r} 英文值为空"
        assert not re.search(r"[\u3400-\u9fff]", value), f"{key!r} 英文值仍含中文：{value!r}"


def test_existing_mod_features_remain_game_mod(source: str, game_mod: str) -> None:
    for callable_name in (
        "list_tianyi_game_mods",
        "check_mod_updates",
        "update_mod",
        "install_tianyi_game_mod",
        "install_tianyi_game_mod_from_url",
        "set_tianyi_game_mod_enabled",
        "set_tianyi_game_mod_priority",
        "uninstall_tianyi_game_mod",
        "restore_tianyi_game_mods_vanilla",
        "list_tianyi_game_mod_profiles",
        "create_tianyi_game_mod_profile",
        "apply_tianyi_game_mod_profile",
        "delete_tianyi_game_mod_profile",
        "export_tianyi_game_mod_profile",
        "inspect_tianyi_game_mod_profile",
        "plan_tianyi_game_mod_profile_import",
        "apply_tianyi_game_mod_profile_import",
        "get_tianyi_game_mod_loader",
        "install_tianyi_game_mod_loader",
        "get_tianyi_game_mod_dependencies",
        "check_tianyi_game_mod_game_updates",
        "open_tianyi_game_mod_folder",
        "list_tianyi_game_mod_loader_backups",
        "restore_tianyi_game_mod_loader_backup",
        "scan_tianyi_game_native_mods",
        "set_tianyi_game_native_mod_enabled",
        "uninstall_tianyi_game_mod_loader",
    ):
        assert f'callable("{callable_name}")' in source, f"既有 Mod callable 丢失：{callable_name}"
    # 旧区块标题和核心按钮 / 文案仍在。
    for text in ("Mod 加载器", "Mod 依赖与顺序", "游戏更新", "添加 Mod", "从链接安装", "Thunderstore 市场", "香蕉网 Mod", "N网 Nexus", "Steam 工坊", "检查更新", "全部更新", "恢复原版", "导出配置", "从文件导入", "加载器备份", "原生 Mod（加载器目录）"):
        assert text in game_mod, f"既有 Mod 功能文案丢失：{text}"


def test_old_nexus_copy_not_left_without_nexus(source: str) -> None:
    # 旧的三段仅 Thunderstore/GameBanana/直链 文案不再出现在界面代码中。
    assert "仅支持 https 的 Thunderstore 页面链接或直链 zip；请只安装可信来源。" not in source
    assert "仅支持 https 的 Thunderstore 页面链接、GameBanana 下载链接或直链 zip；" not in source


# ---------------------------------------------------------------------------
# 7) 行为 harness
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not HARNESS.is_file(), reason="tests/ui/mod_config_harness.cjs missing")
def test_mod_config_behaviour_harness() -> None:
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/index.tsx)")
    result = subprocess.run(
        [NODE, str(HARNESS)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=240,
    )
    if result.returncode != 0:
        raise AssertionError(
            "mod config UI harness failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert "MOD_CONFIG_UI_HARNESS_OK" in result.stdout, result.stdout
    # 要求至少覆盖声明的场景数（防止 harness 被意外清空）。
    assert result.stdout.count("PASS ") >= 9
