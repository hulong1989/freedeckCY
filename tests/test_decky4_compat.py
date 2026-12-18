"""Decky Loader 4.0 / 新版 Steam ESModule 前端兼容契约测试。

背景（2026-12-18）：Decky Loader 4.0.0 适配新版 Steam ESModule 客户端，
@decky/ui 5.0.4 只支持 ESModule Steam，@decky/api 1.2.0（API_VERSION=3，新增 tabsHook）。
本插件不直接 import 这两个包，而是使用 loader 注入的 DFL / SP_REACT / SP_JSX，
并在 src/index.tsx 顶部内联 @decky/api 初始化，因此需要单独的兼容性守卫：

1. package.json / pnpm-lock.yaml 已真正升级到 @decky/ui 5.x / @decky/api 1.2.x，lockfile v9；
2. node_modules 实际安装版本与 lockfile 一致（未安装时跳过）；
3. 源码引用的全部 DFL.* 都是 @decky/ui 5.0.4 的运行时值导出，
   Navigation / Router / staticClasses / gamepadTabbedPageClasses 用到的成员均存在；
   ui5 的 Router 类型缺少 NavigateToLibraryTab，源码必须保持可选链；
4. 内联 API 初始化固定 v2：Decky Loader 3.3.1 最高支持 v2、4.0.0 支持 v1–v3；
   只使用 v2 已有字段，不使用 v3 的 tabsHook（v2 同时兼容两代 loader）；
5. 无旧 webpack 模块查找、无 React 19 已移除 API（defaultProps/propTypes/string refs 等）；
6. staticClasses / gamepadTabbedPageClasses 缺失或为空时安全降级（静态契约 + Node harness）；
7. dist/index.js 是最新源码的构建产物：health / backup restore / mod config callable 齐全，
   保留 DFL/SP_REACT/SP_JSX 全局约定，不含 @decky/ui 源码，并通过 `node --check`；
8. tests/ui/decky4_compat_harness.cjs 行为 harness：loader 4 / 3.3.1 / v1 回退、标题 fallback、
   空 class map 安全返回、路由注册与反注册。

离线：除可选的 Node/TypeScript 子进程外不联网；node_modules 缺失时相关用例自动 skip。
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
PACKAGE_JSON = REPO_ROOT / "package.json"
LOCKFILE = REPO_ROOT / "pnpm-lock.yaml"
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
DIST_INDEX_JS = REPO_ROOT / "dist" / "index.js"
UI_PACKAGE_DIR = REPO_ROOT / "node_modules" / "@decky" / "ui"
API_PACKAGE_DIR = REPO_ROOT / "node_modules" / "@decky" / "api"
ROLLUP_PACKAGE_DIR = REPO_ROOT / "node_modules" / "@decky" / "rollup"
UI_DECLARATION = UI_PACKAGE_DIR / "dist" / "index.d.ts"
EXPORT_PROBE = REPO_ROOT / "tests" / "ui" / "decky5_exports_probe.cjs"
COMPAT_HARNESS = REPO_ROOT / "tests" / "ui" / "decky4_compat_harness.cjs"

# 源码中 DFL.<name> 的全部根名称（2026-12-18 审计基线，新增/删除时请同步）。
EXPECTED_DFL_NAMES = {
    "ButtonItem",
    "ConfirmModal",
    "DialogButton",
    "DialogCheckbox",
    "Dropdown",
    "DropdownItem",
    "Focusable",
    "Navigation",
    "PanelSection",
    "PanelSectionRow",
    "Router",
    "SliderField",
    "Tabs",
    "TextField",
    "ToggleField",
    "gamepadTabbedPageClasses",
    "showModal",
    "staticClasses",
}

# Decky Loader 3.3.1 与 4.0.0 的 connect 都提供的 v2 字段（内联初始化只允许使用这些）。
API_V2_FIELDS = {
    "_version",
    "callable",
    "routerHook",
    "toaster",
    "openFilePicker",
    "addEventListener",
    "removeEventListener",
}

# dist/index.js 必须保留的最新功能 callable（避免忘记 rebuild 或回退到旧产物）。
DIST_REQUIRED_CALLABLES = (
    "get_tianyi_catalog_link_health",
    "get_tianyi_installed_health",
    "get_tianyi_emulator_health",
    "export_tianyi_backup",
    "inspect_tianyi_backup",
    "build_tianyi_backup_restore_plan",
    "restore_tianyi_backup",
    "list_tianyi_game_mod_configs",
    "read_tianyi_game_mod_config",
    "save_tianyi_game_mod_config",
    "restore_tianyi_game_mod_config_backup",
    "check_mod_updates",
    "update_mod",
)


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
        candidates.extend(
            p / "node_modules" / "typescript" for p in pnpm_dir.iterdir() if p.name.startswith("typescript@")
        )
    candidates.extend([Path("/tmp/fdc-build/node_modules/typescript"), Path("/private/tmp/fdc-build/node_modules/typescript")])
    for candidate in candidates:
        if (candidate / "lib" / "typescript.js").is_file() or (candidate / "package.json").is_file():
            return True
    return False


NODE = _find_node()


def _version_tuple(value: str) -> tuple[int, int, int]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", value)
    assert match, f"无法解析版本号: {value!r}"
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _importer_entry(lock_text: str, name: str) -> tuple[str, str]:
    """读取 pnpm-lock.yaml importers 中某个包的 (specifier, resolved version)。"""
    assert "importers:" in lock_text, "pnpm-lock.yaml 缺少 importers 段"
    block = lock_text.split("importers:", 1)[1].split("\npackages:", 1)[0]
    match = re.search(
        rf"'{re.escape(name)}':\n\s+specifier: ([^\s]+)\n\s+version: ([^\s]+)",
        block,
    )
    assert match, f"pnpm-lock.yaml importers 中缺少 {name} 的 specifier/version"
    return match.group(1), match.group(2)


@pytest.fixture(scope="session")
def source_text() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def dist_text() -> str:
    assert DIST_INDEX_JS.is_file(), f"缺少构建产物 {DIST_INDEX_JS}"
    return DIST_INDEX_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def ui5_probe() -> dict:
    if NODE is None:
        pytest.skip("node executable not available")
    if not UI_DECLARATION.is_file():
        pytest.skip("@decky/ui 5.x is not installed (run pnpm install)")
    if not _typescript_available():
        pytest.skip("typescript package not installed (needed to parse @decky/ui declarations)")
    result = subprocess.run(
        [NODE, str(EXPORT_PROBE)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
    )
    if result.returncode != 0:
        raise AssertionError(
            "@decky/ui export probe failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    try:
        payload = json.loads(result.stdout)
    except json.JSONDecodeError as error:
        raise AssertionError(f"@decky/ui export probe stdout is not JSON: {error}\n{result.stdout[:2000]}") from error
    assert payload.get("uiVersion", "").startswith("5."), f"expected @decky/ui 5.x, got {payload.get('uiVersion')}"
    return payload


# ---------------------------------------------------------------------------
# 1) 依赖声明与锁文件
# ---------------------------------------------------------------------------


def test_package_json_requires_decky_ui_5_and_api_1_2() -> None:
    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    dev = package["devDependencies"]
    deps = package["dependencies"]
    assert _version_tuple(dev["@decky/ui"]) >= (5, 0, 4), "@decky/ui 最低要求 ^5.0.4"
    assert _version_tuple(deps["@decky/api"]) >= (1, 2, 0), "@decky/api 最低要求 ^1.2.0"
    assert _version_tuple(dev["@decky/rollup"]) >= (1, 0, 2), "@decky/rollup 不应降级"
    # @decky/ui 是 loader 注入的全局 DFL（devDependency 仅用于类型/导出审计），不能进运行时依赖
    assert "@decky/ui" not in deps, "@decky/ui 不应加入 dependencies，避免整包打进插件"
    assert dev["@decky/ui"].startswith("^"), "@decky/ui 应保持 ^ 范围"
    assert deps["@decky/api"].startswith("^"), "@decky/api 应保持 ^ 范围"


def test_pnpm_lockfile_v9_resolves_upgraded_decky_packages() -> None:
    lock = LOCKFILE.read_text(encoding="utf-8")
    assert re.search(r"^lockfileVersion:\s*['\"]?9(?:\.0)?['\"]?\s*$", lock, re.MULTILINE), (
        "pnpm-lock.yaml 必须保持 lockfileVersion 9"
    )
    ui_spec, ui_version = _importer_entry(lock, "@decky/ui")
    api_spec, api_version = _importer_entry(lock, "@decky/api")
    rollup_spec, rollup_version = _importer_entry(lock, "@decky/rollup")
    assert ui_spec == "^5.0.4", f"lockfile 中 @decky/ui specifier 应为 ^5.0.4，实际 {ui_spec}"
    assert api_spec == "^1.2.0", f"lockfile 中 @decky/api specifier 应为 ^1.2.0，实际 {api_spec}"
    assert rollup_spec == "^1.0.2", f"@decky/rollup 应保持 ^1.0.2，实际 {rollup_spec}"
    assert _version_tuple(ui_version) >= (5, 0, 4), f"lockfile 解析的 @decky/ui 版本过旧: {ui_version}"
    assert _version_tuple(api_version) >= (1, 2, 0), f"lockfile 解析的 @decky/api 版本过旧: {api_version}"
    assert _version_tuple(rollup_version) >= (1, 0, 2)
    assert f"'@decky/ui@{ui_version}':" in lock
    assert f"'@decky/api@{api_version}':" in lock
    for stale in ("@decky/ui@4.11.0", "@decky/api@1.1.3", "specifier: ^4.11.0", "specifier: ^1.1.3"):
        assert stale not in lock, f"pnpm-lock.yaml 仍残留旧依赖: {stale}"


@pytest.mark.skipif(
    not (UI_PACKAGE_DIR / "package.json").is_file() or not (API_PACKAGE_DIR / "package.json").is_file(),
    reason="node_modules not installed (run pnpm install)",
)
def test_installed_node_modules_are_upgraded_and_match_lockfile() -> None:
    lock = LOCKFILE.read_text(encoding="utf-8")
    expected = {
        "@decky/ui": (UI_PACKAGE_DIR, (5, 0, 4)),
        "@decky/api": (API_PACKAGE_DIR, (1, 2, 0)),
        "@decky/rollup": (ROLLUP_PACKAGE_DIR, (1, 0, 2)),
    }
    for name, (package_dir, minimum) in expected.items():
        installed = json.loads((package_dir / "package.json").read_text(encoding="utf-8"))["version"]
        _, locked = _importer_entry(lock, name)
        assert installed == locked, f"{name} node_modules 版本 {installed} 与 lockfile {locked} 不一致"
        assert _version_tuple(installed) >= minimum, f"{name} 实际安装版本过旧: {installed}"
    # @decky/api 1.2.0 自身请求 API v3（含 tabsHook）；插件内联初始化保持 v2 属于有意选择。
    api_dist = (API_PACKAGE_DIR / "dist" / "index.js").read_text(encoding="utf-8")
    assert "const API_VERSION = 3;" in api_dist
    api_package = json.loads((API_PACKAGE_DIR / "package.json").read_text(encoding="utf-8"))
    assert api_package["dependencies"].get("@decky/ui", "").startswith("^5."), "@decky/api 1.2.0 应依赖 @decky/ui 5.x"


# ---------------------------------------------------------------------------
# 2) DFL 导出 / 成员审计（@decky/ui 5.0.4 declarations）
# ---------------------------------------------------------------------------


def test_dfl_root_names_used_by_source_are_audited_baseline(source_text: str) -> None:
    used = set(re.findall(r"\bDFL\.([A-Za-z_$][A-Za-z0-9_$]*)", source_text))
    assert used == EXPECTED_DFL_NAMES, (
        "源码 DFL.* 名称集合发生变化；请同步审计 @decky/ui 5.x 导出并更新 EXPECTED_DFL_NAMES。"
        f" 新增={sorted(used - EXPECTED_DFL_NAMES)} 消失={sorted(EXPECTED_DFL_NAMES - used)}"
    )


def test_every_dfl_binding_used_by_source_is_a_ui5_runtime_export(
    source_text: str, ui5_probe: dict
) -> None:
    used = set(re.findall(r"\bDFL\.([A-Za-z_$][A-Za-z0-9_$]*)", source_text))
    value_exports = set(ui5_probe["valueExports"])
    missing = sorted(used - value_exports)
    assert not missing, f"@decky/ui {ui5_probe['uiVersion']} 的运行时导出缺少 DFL 名称: {missing}"
    assert ui5_probe["exportCount"] >= 200, "@decky/ui 导出解析结果异常偏少"


def test_navigation_router_and_class_map_members_match_ui5(source_text: str, ui5_probe: dict) -> None:
    navigation_used = set(re.findall(r"DFL\.Navigation\.([A-Za-z_$][A-Za-z0-9_$]*)", source_text))
    assert navigation_used == {
        "Navigate",
        "NavigateBack",
        "NavigateToExternalWeb",
        "NavigateToLibraryTab",
    }
    assert navigation_used <= set(ui5_probe["navigationMembers"]), "DFL.Navigation 成员在 @decky/ui 5.x 缺失"

    router_used = set(re.findall(r"DFL\.Router\.([A-Za-z_$][A-Za-z0-9_$]*)", source_text))
    assert "CloseSideMenus" in router_used and "CloseSideMenus" in ui5_probe["routerMembers"]
    # ui5.0.4 的 CSteamUIStore 类型已没有 NavigateToLibraryTab；保留可选链，旧 loader / 旧 ui 仍可回退。
    assert "NavigateToLibraryTab" in router_used
    assert "NavigateToLibraryTab" not in ui5_probe["routerMembers"]
    assert "DFL.Router.NavigateToLibraryTab?." in source_text, (
        "DFL.Router.NavigateToLibraryTab 在 ui5 缺失，源码必须保持可选链"
    )

    gamepad_used = set(re.findall(r'getGamepadTabClass\(classMap,\s*"([^"]+)"\)', source_text))
    assert gamepad_used == {"Tab", "TabsRowScroll", "TabRowTabs", "Active", "Selected"}
    assert gamepad_used <= set(ui5_probe["gamepadTabClassKeys"]), (
        "DFL.gamepadTabbedPageClasses 用到的成员在 @decky/ui 5.x 缺失"
    )
    assert "Title" in ui5_probe["staticClassKeys"], "DFL.staticClasses.Title 在 @decky/ui 5.x 缺失"
    assert set(re.findall(r'resolveStaticClassByKey\("([^"]+)"\)', source_text)) == {
        "TopCapsule",
        "Header",
        "AppDetailsRoot",
    }


# ---------------------------------------------------------------------------
# 3) 内联 API 初始化 / webpack / React 19
# ---------------------------------------------------------------------------


def test_inline_api_init_is_pinned_to_v2_for_loader_331_and_4(source_text: str) -> None:
    assert re.search(r"^const API_VERSION = 2;$", source_text, re.MULTILINE), "内联 API 初始化必须保持 v2"
    assert "internalAPIConnection.connect(API_VERSION, manifest.name)" in source_text
    assert "internalAPIConnection.connect(1, manifest.name)" in source_text, "旧 loader 的 v1 回退应保留"
    assert "tabsHook" not in source_text, "v2 初始化不得使用只有 v3 才提供的 tabsHook"
    api_fields = set(re.findall(r"\bapi\.([A-Za-z_$][A-Za-z0-9_$]*)", source_text))
    assert api_fields <= API_V2_FIELDS, f"内联初始化使用了 v2 未承诺的字段: {sorted(api_fields - API_V2_FIELDS)}"
    assert {"_version", "callable", "routerHook", "toaster", "openFilePicker"} <= api_fields
    assert "addEventListener" in api_fields and 'typeof api.addEventListener !== "function"' in source_text
    # 注释需要说明两代 loader 的版本边界，防止以后被无意改成 v3。
    assert "3.3.1" in source_text and "4.0.0" in source_text
    assert "v1" in source_text and "v3" in source_text


def test_no_legacy_webpack_lookups_or_direct_decky_imports(source_text: str) -> None:
    for token in (
        "findModuleByExport",
        "findModuleExport",
        "findModule",
        "webpackChunksteamui",
        "__webpack",
        "webpack",
    ):
        assert token not in source_text, f"源码仍含旧 webpack 专属逻辑: {token}"
    assert not re.search(r"from\s+[\"']@decky/(?:ui|api)[\"']", source_text), (
        "源码必须继续走 loader 注入的 DFL / 内联 API 初始化，不应直接 import @decky/ui 或 @decky/api"
    )
    assert "SP_REACTDOM" not in source_text
    assert "window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit" in source_text


def test_no_removed_react_19_apis_in_source(source_text: str) -> None:
    """React 19 移除 defaultProps/propTypes/string refs 等旧 API；当前源码与 bundle 均未使用。"""
    for token in (
        "defaultProps",
        "propTypes",
        "findDOMNode",
        "ReactDOM.render",
        "createFactory",
        "UNSAFE_",
        "componentWillMount",
        "componentWillReceiveProps",
        "componentWillUpdate",
    ):
        assert token not in source_text, f"源码使用了 React 19 已移除/不推荐的 API: {token}"
    assert not re.search(r"\bref\s*[:=]\s*[\"']", source_text), "源码仍存在 string ref"
    # 仅通过 loader 注入的 SP_REACT 使用 React（@decky/rollup 会把 react import 映射为全局）
    assert 'import * as SP_REACT from "react";' in source_text
    assert 'from "react/jsx-runtime"' in source_text


# ---------------------------------------------------------------------------
# 4) staticClasses / gamepadTabClass 安全降级（静态契约）
# ---------------------------------------------------------------------------


def test_title_and_class_map_fallbacks_are_present(source_text: str, dist_text: str) -> None:
    expected_line = 'className: DFL.staticClasses?.Title || "freedeckcy-title-view"'
    assert expected_line in source_text
    assert "DFL.staticClasses.Title" not in source_text, "仍存在会直接解引用 DFL.staticClasses 的旧写法"
    assert "const root = DFL && DFL.staticClasses;" in source_text
    assert 'const wanted = String(key || "").trim();' in source_text
    assert "function getGamepadTabClassMap()" in source_text
    assert "function getGamepadTabClass(map, key)" in source_text
    assert 'const usableKeys = ["Tab", "TabsRowScroll", "TabRowTabs", "Active", "Selected"];' in source_text
    assert "typeof map[key] === \"string\" && map[key].trim()" in source_text
    # 构建产物必须包含新 fallback，不能在 ui5 class map 为空时沿用旧直接访问。
    assert expected_line in dist_text
    assert "DFL.staticClasses.Title" not in dist_text
    assert "freedeckcy-title-view" in dist_text
    assert "getGamepadTabClassMap" in dist_text and "getGamepadTabClass(" in dist_text


# ---------------------------------------------------------------------------
# 5) 构建产物：最新功能、全局约定、语法
# ---------------------------------------------------------------------------


def test_dist_bundle_contains_latest_features_and_decky4_globals(dist_text: str) -> None:
    for name in DIST_REQUIRED_CALLABLES:
        assert f'callable("{name}")' in dist_text, f"dist/index.js 缺少最新 callable: {name}（是否忘记 rebuild？）"
    for phrase in ("链接正常", "可能失效", "检测中...", "恢复冲突处理", "Mod 配置编辑器"):
        assert phrase in dist_text, f"dist/index.js 缺少最新 UI 文案: {phrase}"

    assert "const API_VERSION = 2;" in dist_text
    assert "connect(API_VERSION, manifest.name)" in dist_text
    assert "window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit" in dist_text
    assert "tabsHook" not in dist_text, "dist 不应使用 v3 tabsHook"
    assert "_local_SP_JSX = { jsx: SP_JSX.jsx, jsxs: SP_JSX.jsxs, Fragment: SP_JSX.Fragment }" in dist_text
    assert "SP_REACT." in dist_text and "SP_JSX." in dist_text
    assert not re.search(r"^import\s", dist_text, re.MULTILINE), "dist 是纯 ESModule 产物，不应在顶部 import 依赖"
    # 确认没有把 @decky/ui 5.x 的完整源码（module-system / classData）打进插件。
    for bundled_marker in ("findModuleByExport", "webpackChunksteamui", "classModuleMap", "findClassModule"):
        assert bundled_marker not in dist_text, f"dist/index.js 疑似打包了 @decky/ui 源码: {bundled_marker}"
    assert "createVarMapping" not in dist_text
    assert "DFL." in dist_text and "SP_REACT" in dist_text


@pytest.mark.skipif(NODE is None, reason="node executable not available")
def test_dist_bundle_passes_node_syntax_check() -> None:
    result = subprocess.run(
        [NODE, "--check", str(DIST_INDEX_JS)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, f"node --check dist/index.js failed:\n{result.stderr}"
    assert "export { index as default };" in DIST_INDEX_JS.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# 6) 行为 harness（loader 4 / 3.3.1 / v1 / DFL class map 降级 / 路由）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not COMPAT_HARNESS.is_file(), reason="tests/ui/decky4_compat_harness.cjs missing")
def test_decky4_compat_behaviour_harness() -> None:
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/index.tsx)")
    result = subprocess.run(
        [NODE, str(COMPAT_HARNESS)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=240,
    )
    if result.returncode != 0:
        raise AssertionError(
            "Decky 4 compat harness failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert "DECKY4_COMPAT_HARNESS_OK" in result.stdout, result.stdout
    assert result.stdout.count("PASS ") >= 5, f"harness 场景数不足: {result.stdout}"
    assert "tabsHook" not in result.stdout
