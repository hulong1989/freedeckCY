"""FreedeckCY 品牌显示名与技术标识的离线契约测试（v0.58.27）。

背景：v0.58.27 把用户可见品牌从 ``freedeckCY`` 统一为 ``FreedeckCY``，并把
Decky 插件身份名（plugin.json 的 name、前端 manifest.name、definePlugin 返回的
name、自更新 utilities/install_plugin 的 name 参数）同步改为 ``FreedeckCY``。
插件目录 / zip 顶层目录 / 数据目录 / 环境变量 / 路由 / UA / 备份格式 / 云存档根 /
localStorage key / 发布包名仍是旧的 technical identifier，**不能**跟着大写。

Decky Loader 4.0 的 ``PluginBrowser.find_plugin_folder()`` 按 plugin.json 的
``name`` 匹配已安装插件；设置/数据/日志目录则按 ``plugin_directory``
（zip 顶层目录，仍为 ``freedeckCY``）。因此改名是展示名/identity 的变更，
既有数据不丢；但 v0.58.26 及更早版本的自动更新仍以旧 name 调
``utilities/install_plugin``，首次升级可能需要重启 Decky Loader 或从文件重装
（见 CHANGELOG / README 的升级说明）。本文件把上述约束钉死，避免后续把
技术标识误大写或让 identity 不一致。
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
PLUGIN_JSON = REPO_ROOT / "plugin.json"
PACKAGE_JSON = REPO_ROOT / "package.json"


def _text(rel: str) -> str:
    return (REPO_ROOT / rel).read_text(encoding="utf-8")


def _index_source() -> str:
    return INDEX_TSX.read_text(encoding="utf-8")


def _plugin_metadata() -> dict:
    return json.loads(PLUGIN_JSON.read_text(encoding="utf-8"))


def _tracked_text_files() -> list[Path]:
    """返回 git 跟踪的文本文件（不含 dist/ 构建产物与二进制）。"""
    try:
        raw = subprocess.run(
            ["git", "ls-files", "-z"],
            cwd=REPO_ROOT,
            capture_output=True,
            timeout=20,
            check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        raw = b""
    if raw:
        candidates = [REPO_ROOT / name for name in raw.decode("utf-8", "replace").split("\0") if name]
    else:
        candidates = [
            path
            for path in REPO_ROOT.rglob("*")
            if path.is_file()
            and not any(
                part in {".git", "node_modules", ".venv", ".pydeps", ".tmp", "dist", "dist-artifacts", "__pycache__"}
                for part in path.parts
            )
        ]
    out: list[Path] = []
    for path in candidates:
        try:
            rel = path.relative_to(REPO_ROOT)
        except ValueError:
            continue
        if rel.parts and rel.parts[0] == "dist":
            continue  # 构建产物：sourcemap 的 decky://.../plugin/<name>/... 路径按 plugin.json name 生成
        if path.suffix.lower() in {".png", ".jpg", ".jpeg", ".zip", ".7z", ".gz", ".wasm", ".ico", ".woff", ".woff2"}:
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        if b"\0" in data[:4096]:
            continue
        out.append(path)
    return out


# ---------------------------------------------------------------------------
# 1) Decky identity：四处 name 必须一致（Loader 以 plugin.json name 为 key）
# ---------------------------------------------------------------------------


def test_loader_identity_name_is_consistent_across_manifest_define_plugin_and_install_call() -> None:
    """plugin.json name == manifest.name == definePlugin.name == install_plugin 参数。"""
    plugin = _plugin_metadata()
    source = _index_source()

    assert plugin["name"] == "FreedeckCY", "plugin.json 的显示名/identity 应为 FreedeckCY"

    manifest = re.search(r"const manifest = (\{[^\n]+\});", source)
    assert manifest, "src/index.tsx 顶部应保留 const manifest = {...};"
    assert json.loads(manifest.group(1)) == {"name": "FreedeckCY"}, "manifest.name 必须与 plugin.json name 一致"

    define_block = source[source.index("definePlugin(") :]
    defined = re.search(r'return\s*\{\s*name:\s*"([^"]+)"\s*,\s*titleView:', define_block)
    assert defined, "definePlugin 返回值应保留 name / titleView 字段"
    assert defined.group(1) == plugin["name"], "definePlugin 返回的 name 必须与 plugin.json name 一致"

    install_names = re.findall(r'utilities/install_plugin"\s*,\s*[^,]+,\s*"([^"]+)"', source)
    assert install_names == ["FreedeckCY"], (
        "自更新调用 utilities/install_plugin 必须传与 plugin.json 相同的 name（Decky 按 name 找已安装插件）；"
        f"实际: {install_names!r}"
    )

    title = re.search(r'titleView:\s*SP_JSX\.jsx\("div",\s*\{[^}]*children:\s*"([^"]+)"', source)
    assert title and title.group(1) == "FreedeckCY", "titleView 应显示 FreedeckCY 品牌名"

    # 构建产物必须含新 identity / 展示品牌，并保留技术 class 名。
    dist_text = (REPO_ROOT / "dist" / "index.js").read_text(encoding="utf-8")
    assert 'const manifest = { "name": "FreedeckCY" }' in dist_text, "dist/index.js 的 manifest.name 未重建为 FreedeckCY"
    assert 'utilities/install_plugin", target.url, "FreedeckCY"' in dist_text, "dist 中自更新 install_plugin 参数未重建为 FreedeckCY"
    assert 'children: "FreedeckCY"' in dist_text, "dist 中 titleView 未重建为 FreedeckCY"
    assert '"freedeckcy-title-view"' in dist_text, "dist 中技术 class 名 freedeckcy-title-view 应保持不变"


def test_plugin_metadata_keeps_author_tags_and_image() -> None:
    """plugin.json 的 author / tags / image 保持不变（image URL 属技术标识）。"""
    plugin = _plugin_metadata()
    assert plugin["author"] == "Panyiwei"
    assert plugin["publish"]["tags"] == ["downloader", "cloud", "utility", "steam-deck"]
    assert plugin["publish"]["image"] == (
        "https://raw.githubusercontent.com/hulong1989/freedeckCY/main/docs/store-banner.png"
    )
    assert plugin["api_version"] == 1 and plugin["flags"] == []


# ---------------------------------------------------------------------------
# 2) 插件目录 / zip 顶层目录 / NPM 包名仍是 freedeckCY（与 identity 解耦）
# ---------------------------------------------------------------------------


def test_plugin_directory_and_zip_top_level_stay_freedeckCY() -> None:
    """Decky 的 plugin_directory 仍是 freedeckCY：设置/数据目录不受改名影响。"""
    check_release = _text("scripts/check_release.py")
    verify_no_node = _text("scripts/verify_no_node_package.py")
    package_sh = _text("scripts/package.sh")

    assert re.search(r'^PLUGIN_NAME = "freedeckCY"$', check_release, re.M)
    assert re.search(r'^PLUGIN_NAME = "freedeckCY"$', verify_no_node, re.M)
    assert re.search(r'^PLUGIN_NAME="freedeckCY"$', package_sh, re.M)

    plugin = _plugin_metadata()
    assert plugin["name"] != "freedeckCY", "identity 已改为 FreedeckCY，而 on-disk 目录仍为 freedeckCY（两者解耦）"

    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    assert package["name"] == "freedeckcy", "package.json 的 NPM 包名保持小写"
    assert "freedeckcy" in package["keywords"]

    source = _index_source()
    for literal in (
        'const SETTINGS_ROUTE = "/freedeckcy/settings";',
        'const LIBRARY_ROUTE = "/freedeckcy/library";',
        'const LIBRARY_TIME_BLOCK_ID = "freedeckcy-library-times";',
    ):
        assert literal in source, f"技术路由/常量应保持不变: {literal}"
    assert 'const LANGUAGE_KEY = "freedeckcy.language";' in _text("src/i18n.ts"), (
        "localStorage 语言键必须保持 freedeckcy.language"
    )


# ---------------------------------------------------------------------------
# 3) 用户可见品牌已换成 FreedeckCY，旧展示品牌不残留
# ---------------------------------------------------------------------------


def test_user_visible_ui_and_i18n_use_FreedeckCY() -> None:
    """QAM 标题 / toast / 面板标题 / i18n / Web 页面 / 元数据描述都使用 FreedeckCY。"""
    source = _index_source()
    assert "freedeckCY" not in source, "src/index.tsx 用户可见文案不应再残留 freedeckCY 展示品牌"
    assert source.count("FreedeckCY") >= 130, "src/index.tsx 的 FreedeckCY 展示文案数量异常偏低"

    for rel in ("src/i18n.en.ts", "src/i18n.missing.ts", "src/i18n.ts"):
        text = _text(rel)
        assert "freedeckCY" not in text, f"{rel} 不应残留旧展示品牌"
    assert '"FreedeckCY 自检": "FreedeckCY Self-check"' in _text("src/i18n.en.ts")
    assert '"FreedeckCY 设置": "FreedeckCY Settings"' in _text("src/i18n.missing.ts")
    assert '"已登录 FreedeckCY 账号": "Signed in to FreedeckCY account"' in _text("src/i18n.missing.ts")

    index_html = _text("defaults/tianyi_library_ui/index.html")
    assert "<title>FreedeckCY</title>" in index_html
    assert '<h1 class="brand">FreedeckCY</h1>' in index_html
    login_html = _text("defaults/tianyi_library_ui/login_bridge.html")
    assert "<title>FreedeckCY 天翼登录</title>" in login_html
    assert "欢迎使用FreedeckCY" in login_html
    assert '"FreedeckCY"' in _text("defaults/tianyi_library_ui/app.js")

    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    assert package["description"].startswith("FreedeckCY ")
    assert _text("README.md").splitlines()[0] == "# FreedeckCY"
    assert _text("README.en.md").splitlines()[2] == "# FreedeckCY"


def test_python_user_visible_brand_strings_use_FreedeckCY() -> None:
    """Python 侧的诊断包标题、本地服务名、错误文案都改为 FreedeckCY。"""
    diagnostics = _text("py_modules/diagnostics_flow.py")
    assert 'FreedeckCY 诊断包\\n\\n' in diagnostics
    assert "freedeckCY 诊断包" not in diagnostics

    server = _text("py_modules/server_manager.py")
    assert '"name": "FreedeckCY"' in server
    assert '"message": "FreedeckCY local server running"' in server

    shortcuts = _text("py_modules/steam_shortcuts.py")
    assert "未找到对应 FreedeckCY 快捷方式" in shortcuts
    assert "未找到对应 freedeckCY 快捷方式" not in shortcuts

    playtime = _text("py_modules/playtime_flow.py")
    assert "不属于 FreedeckCY 安装记录" in playtime
    assert "不属于 freedeckCY 安装记录" not in playtime

    backup = _text("py_modules/backup_migrate.py")
    assert "不是 FreedeckCY 备份包" in backup
    assert 'APP_NAME = "freedeckCY"' in backup, "备份格式 APP_NAME 必须保持 freedeckCY"

    emulator = _text("py_modules/emulator_health.py")
    assert "通过 FreedeckCY 游戏库安装" in emulator
    assert "freedeckCY 适配的版本" not in emulator


# ---------------------------------------------------------------------------
# 4) 技术标识保留清单（任何一项被误改都会破坏兼容性）
# ---------------------------------------------------------------------------


def test_technical_identifiers_are_preserved() -> None:
    """仓库/URL、env、数据目录、云存档根、备份格式、UA、路由、zip 顶层目录等保持原样。"""
    required = {
        "py_modules/backup_migrate.py": ['APP_NAME = "freedeckCY"'],
        "py_modules/cloud_save_flow.py": ['CLOUD_SAVE_UPLOAD_ROOT = "freedeckCYCloudSaves"'],
        "py_modules/tianyi_cloud_upload.py": ['CLOUD_SAVE_ROOT_FOLDER = "freedeckCYCloudSaves"'],
        "py_modules/config.py": ['DECKY_SEND_DIR = os.path.join(SHARE_DIR, "freedeckCY")', "FREEDECKCY_"],
        "py_modules/download_queue.py": ['os.path.join(os.path.expanduser("~"), ".local", "share", "freedeckCY")'],
        "py_modules/emulator_health.py": ['os.path.join(home, ".local", "share", "freedeckCY")'],
        "py_modules/storage_options.py": ['os.path.join(real, "freedeckCY", "downloads")', 'home_dir, "Games", "freedeckCY"'],
        "py_modules/quark_client.py": ['QUARK_SAVE_DIR_NAME = "freedeckCY"', 'QUARK_SAVE_DIR_PATH = "/freedeckCY"'],
        "py_modules/web_account_flow.py": ['SAVE_VAULT_FORMAT = "freedeckCY-save-vault-v1"'],
        "py_modules/storage_cleanup.py": ['UPDATE_FILE_PREFIX = "freedeckCY-v"'],
        "py_modules/steam_shortcuts.py": ['FREEDECKCY_LAUNCH_PREFIX = "freedeckcy:tianyi:"'],
        "py_modules/gamebanana_client.py": ['"freedeckCY-gamebanana-client/1.0 (+https://github.com/hulong1989/freedeckCY)"'],
        "py_modules/update_flow.py": ['"User-Agent": "freedeckCY"', "api.github.com/repos/hulong1989/freedeckCY"],
        "py_modules/nexus_client.py": ['APPLICATION_NAME = "freedeckCY"'],
        "py_modules/steam_workshop_client.py": ['APPLICATION_NAME = "freedeckCY"'],
        "scripts/check_release.py": ['PLUGIN_NAME = "freedeckCY"'],
        "scripts/package.sh": ['PLUGIN_NAME="freedeckCY"'],
        "scripts/verify_no_node_package.py": ['PLUGIN_NAME = "freedeckCY"'],
        "README.md": [
            "https://github.com/hulong1989/freedeckCY",
            "~/.local/share/freedeckCY/",
            "freedeckCYCloudSaves",
            "freedeckCY-v",
        ],
        "docs/DEVELOPMENT.md": ["~/.local/share/freedeckCY/", "freedeckCY/", "freedeckCYCloudSaves"],
    }
    for rel, needles in required.items():
        text = _text(rel)
        for needle in needles:
            assert needle in text, f"技术标识被误改: {rel} 缺少 {needle!r}"


def test_no_technical_identifier_was_brand_cased() -> None:
    """全仓扫描：技术标识不能被误改成 FreedeckCYCloudSaves / FreedeckCY/ 等。"""
    forbidden = (
        "FreedeckCYCloudSaves",
        "FreedeckCY/",
        "FreedeckCY-v",
        "FreedeckCY.exe",
        "FreedeckCY_",
        "FreedeckCYcy",
    )
    hits: list[str] = []
    self_path = Path(__file__).resolve()
    for path in _tracked_text_files():
        if path.resolve() == self_path:
            continue  # 本文件自身携带 forbidden 清单字面量
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for needle in forbidden:
            if needle in text:
                hits.append(f"{path.relative_to(REPO_ROOT)}: {needle}")
    assert not hits, "发现被误大写的技术标识:\n" + "\n".join(hits[:20])


# ---------------------------------------------------------------------------
# 5) 版本 / CHANGELOG / README：品牌与一次性升级说明
# ---------------------------------------------------------------------------


def test_changelog_and_readme_document_brand_and_upgrade_note() -> None:
    """v0.58.27 品牌条目仍须保留品牌变更与 ≤0.58.26 升级注意（0.58.28 起按小节查）。

    0.58.28 起 CHANGELOG 顶部是当次修复条目；品牌说明保留在 v0.58.27 小节，
    因此按小节取正文，而不是只看文件开头。
    """
    package = json.loads(PACKAGE_JSON.read_text(encoding="utf-8"))
    version = package["version"]
    assert version == "0.58.31"

    for rel in ("CHANGELOG.md", "CHANGELOG.en.md"):
        text = _text(rel)
        assert text.startswith(f"## v{version}\n"), f"{rel} 顶部应新增 v{version} 条目"
        marker = "\n## v0.58.27\n"
        assert marker in text, f"{rel} 应保留 v0.58.27 品牌条目"
        brand_section = text.split(marker, 1)[1].split("\n## ", 1)[0]
        assert "FreedeckCY" in brand_section
        assert "0.58.26" in brand_section, f"{rel} v0.58.27 品牌条目应说明 ≤0.58.26 的一次性升级注意"
        assert "Decky Loader" in brand_section
        assert "freedeckCY" in brand_section, f"{rel} v0.58.27 品牌条目应说明技术标识仍保持 freedeckCY"
        head = text.split("\n## ", 1)[0]
        assert "FreedeckCY" in head, f"{rel} 顶部 {version} 条目也应提到 FreedeckCY"

    for rel in ("README.md", "README.en.md"):
        text = _text(rel)
        assert version in text, f"{rel} 应包含当前版本 {version}"
        assert "FreedeckCY" in text

    readme = _text("README.md")
    assert "0.58.26" in readme and "Decky Loader" in readme, "README 应写明旧版升级注意"
    assert "plugin.json" in readme and "name" in readme, "README 应说明 plugin.json name / 目录解耦"
