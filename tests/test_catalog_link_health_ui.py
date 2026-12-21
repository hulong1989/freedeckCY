"""下载源链接健康 UI 契约测试：详情页标签、优先选源、手动覆盖、防串台与 i18n。

静态契约（始终可跑）：
1. callable 接线只在 GameDetailModal 里出现（批量/库列表不请求健康）；
2. 打开详情按 providerOptions 的不同 game_id 去重、最多 12 个并发查询，带 12s 超时；
   切游戏/卸载用请求序号 + cancelled 防串台；失败静默（catch 返回空 items）；
3. server / provider / provider_label → 天翼/百度/夸克/迅雷 的健壮映射；
   10 种状态（含 Web 1.85.2 的 missing_pwd）→ 链接正常 / 提取码未验证 / 缺少提取码 /
   可能失效（按严重度） / 未检测 的文案与色系；
4. 仅当用户未手动点选、默认源为「可能失效」且存在 ok/alive_pwd_unverified 时自动
   改选第一个健康源；手动点选（handleSelectProvider）后不再自动覆盖；
5. 安装按钮仍用 activeProvider.game_id 且不被健康状态禁用；文案/时间/提示 key 都已
   写入英文词典；时间与 provider_label 等动态内容使用 data-fdc-i18n-skip；
6. 内联 CSS 新增 `.fdc-source-health*` 样式。

行为 harness（Node 可用时）真正挂载 GameDetailModal：
``tests/ui/link_health_harness.cjs`` 覆盖加载标签、自动选源（仅首次）、手选不被覆盖、
未检测/失败静默、alive_pwd_unverified 可选、切游戏防串台、安装参数与纯函数映射。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

import catalog_health_client

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
I18N_EN = REPO_ROOT / "src" / "i18n.en.ts"
HARNESS = REPO_ROOT / "tests" / "ui" / "link_health_harness.cjs"

CJK_RE = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")

NEW_I18N_KEYS = {
    "链接正常": "Link OK",
    "提取码未验证": "Passcode unverified",
    "缺少提取码": "Missing passcode",
    "可能失效": "May be invalid",
    "未检测": "Not checked",
    "检测中...": "Checking...",
    "最近检测": "Last checked",
    "已优先选择更健康的下载源": "A healthier download source was selected",
    "当前来源可能失效，建议切换到：": "The current source may be invalid. Suggested switch: ",
    "链接健康查询超时": "Link health query timed out",
}

HEALTHY_STATUSES = {"ok", "alive_pwd_unverified"}
BAD_STATUSES = {"dead", "error", "empty", "pwd_invalid", "missing_pwd", "blocked"}
WARN_RISK_STATUSES = {"unknown", "unsupported"}


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def en_source() -> str:
    assert I18N_EN.is_file(), f"缺少英文词典 {I18N_EN}"
    return I18N_EN.read_text(encoding="utf-8")


def _top_level_block(source: str, name: str) -> str:
    match = re.search(
        rf"^(?:function\s+{re.escape(name)}\s*\(|const\s+{re.escape(name)}\s*=)",
        source,
        re.M,
    )
    assert match, f"src/index.tsx 找不到顶层声明 {name}"
    rest = source[match.start() + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.M)
    end = len(source) if next_decl is None else match.start() + 1 + next_decl.start()
    return source[match.start() : end]


@pytest.fixture(scope="session")
def detail_source(source: str) -> str:
    return _top_level_block(source, "GameDetailModal")


def _en_value(en_source: str, key: str) -> str | None:
    quoted = json.dumps(key, ensure_ascii=False)
    match = re.search(re.escape(quoted) + r"\s*:\s*(\"(?:[^\"\\]|\\.)*\")", en_source)
    if match is None:
        return None
    return json.loads(match.group(1))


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
            p / "node_modules" / "typescript"
            for p in pnpm_dir.iterdir()
            if p.name.startswith("typescript@")
        )
    candidates.extend(
        [Path("/tmp/fdc-build/node_modules/typescript"), Path("/private/tmp/fdc-build/node_modules/typescript")]
    )
    for candidate in candidates:
        if (candidate / "lib" / "typescript.js").is_file() or (candidate / "package.json").is_file():
            return True
    return False


NODE = _find_node()


# ---------------------------------------------------------------------------
# 1) callable 接线：仅详情页、按 provider game_id 去重、有上限、带超时
# ---------------------------------------------------------------------------


def test_callable_declared_and_only_used_by_detail_modal(source: str, detail_source: str) -> None:
    assert 'const getTianyiCatalogLinkHealth = callable("get_tianyi_catalog_link_health");' in source
    calls = re.findall(r"\bgetTianyiCatalogLinkHealth\s*\(", source)
    assert len(calls) == 1, f"健康查询只允许在详情页调用一次（实际 {len(calls)} 处）"
    assert "getTianyiCatalogLinkHealth(" in detail_source, "健康查询调用必须位于 GameDetailModal"
    assert "getTianyiCatalogLinkHealth({ game_id: gameId })" in detail_source, "查询 payload 必须是 {game_id}"
    assert "withTimeout(getTianyiCatalogLinkHealth(" in detail_source, "健康请求必须带前端超时"
    assert "SOURCE_HEALTH_TIMEOUT_MS" in detail_source
    timeout = re.search(r"const SOURCE_HEALTH_TIMEOUT_MS = (\d+);", source)
    assert timeout, "缺少 SOURCE_HEALTH_TIMEOUT_MS"
    assert 5000 <= int(timeout.group(1)) <= 20000, "前端健康查询超时应远小于页面卡死阈值（建议 12s）"


def test_request_ids_are_deduped_capped_and_fallback_to_item(source: str, detail_source: str) -> None:
    fn = _top_level_block(source, "sourceHealthRequestGameIds")
    assert "ids.includes(gameId)" in fn, "provider game_id 必须去重"
    assert "DETAIL_HEALTH_MAX_PROVIDERS" in fn, "请求数量必须有上限"
    assert "detailGameId" in fn, "没有 provider id 时回退 props.item.game_id"
    cap = re.search(r"const DETAIL_HEALTH_MAX_PROVIDERS = (\d+);", source)
    assert cap, "缺少 DETAIL_HEALTH_MAX_PROVIDERS"
    assert 8 <= int(cap.group(1)) <= 12, "详情健康查询最多 8–12 个不同 provider game_id"
    assert "sourceHealthRequestGameIds(providerOptions, detailGameId)" in detail_source
    assert "providerGameIdsKey" in detail_source, "请求 ID 必须归一化为稳定依赖，避免 re-render 重复请求"
    assert "detailGameId, providerGameIdsKey" in detail_source, "effect 依赖应为 game_id + provider 请求 key"


def test_detail_health_effect_guards_race_and_unmount(source: str, detail_source: str) -> None:
    assert "healthRequestSeqRef" in detail_source, "缺少请求序号，无法防切游戏串台"
    assert "healthRequestSeqRef.current" in detail_source
    assert "let cancelled = false;" in detail_source, "缺少 effect cleanup 的 cancelled 标记"
    assert re.search(r"if \(cancelled \|\| seq !== healthRequestSeqRef\.current\)", detail_source), (
        "迟到响应必须同时校验 cancelled 与请求序号"
    )
    assert re.search(r"return \(\) => \{\s*cancelled = true;\s*\};", detail_source), "effect cleanup 必须置 cancelled"
    assert "providerTouchedRef.current = false;" in detail_source, "切游戏时必须重置手动点选标记"
    assert 'setSelectedProviderId("");' in detail_source, "切游戏时必须清空旧源选择"
    assert "setHealthAutoPicked(false);" in detail_source
    assert "catch (error)" in detail_source and "return { gameId: gameId, items: [] };" in detail_source, (
        "单个 provider 健康请求失败必须静默降级为空 items"
    )
    assert "Promise.all(requestedIds.map(" in detail_source, "多个 provider 的查询应并发（Promise.all）"
    # 失败静默：健康请求处不得出现 toast / setError 之类的用户可见错误。
    seq_at = detail_source.find("const seq = ++healthRequestSeqRef.current;")
    assert seq_at != -1, "找不到详情健康 effect 的请求序号"
    effect_start = detail_source.rfind("SP_REACT.useEffect(() => {", 0, seq_at)
    effect_end = detail_source.find("}, [detailGameId, providerGameIdsKey]);", seq_at)
    assert effect_start != -1 and effect_end != -1, "找不到详情健康 effect"
    effect = detail_source[effect_start:effect_end]
    assert "getTianyiCatalogLinkHealth" in effect
    for bad in ("toastError", "toaster.toast", "setSourceHealthError"):
        assert bad not in effect, f"健康查询失败不应出现 {bad}（要求静默）"


# ---------------------------------------------------------------------------
# 2) 状态映射：server codes / provider / provider_label / 白名单 / 严重度
# ---------------------------------------------------------------------------


def test_provider_kind_mapping_covers_codes_and_names(source: str) -> None:
    fn = _top_level_block(source, "sourceHealthProviderKind")
    for token in (
        '"t"',
        '"b"',
        '"q"',
        '"x"',
        "tianyi",
        "天翼",
        "189",
        "baidu",
        "百度",
        "quark",
        "夸克",
        "xunlei",
        "迅雷",
    ):
        assert token in fn, f"provider 映射缺少 {token}"
    assert ".includes(" in fn, "provider / provider_label 应使用包含匹配（健壮映射）"
    option_fn = _top_level_block(source, "sourceHealthProviderKindForOption")
    for field in ("option.server", "option.provider", "option.provider_label"):
        assert field in option_fn, f"option 映射必须检查 {field}"


def test_status_constants_align_with_backend_whitelist(source: str) -> None:
    for status in catalog_health_client.HEALTH_STATUSES:
        assert f'"{status}"' in source, f"前端状态映射缺少后端白名单状态 {status}"
    healthy = re.search(r"const SOURCE_HEALTH_HEALTHY_STATUSES = \[([^\]]*)\];", source)
    assert healthy, "缺少 SOURCE_HEALTH_HEALTHY_STATUSES"
    healthy_set = set(re.findall(r'"([^"]+)"', healthy.group(1)))
    assert healthy_set == HEALTHY_STATUSES
    bad = re.search(r"const SOURCE_HEALTH_BAD_STATUSES = \[([^\]]*)\];", source)
    assert bad, "缺少 SOURCE_HEALTH_BAD_STATUSES"
    assert set(re.findall(r'"([^"]+)"', bad.group(1))) == BAD_STATUSES
    risky = re.search(r"const SOURCE_HEALTH_RISK_STATUSES = ([^;]+);", source)
    assert risky and "SOURCE_HEALTH_BAD_STATUSES.concat" in risky.group(1)
    assert '"unknown"' in source and '"unsupported"' in source
    assert set(catalog_health_client.HEALTH_STATUSES) == HEALTHY_STATUSES | BAD_STATUSES | WARN_RISK_STATUSES


def test_status_labels_tones_and_hints(source: str) -> None:
    fn = _top_level_block(source, "sourceHealthStatusMeta")
    assert 'label: "链接正常"' in fn and 'tone: "ok"' in fn
    assert 'label: "提取码未验证"' in fn and 'tone: "warn"' in fn
    assert 'label: "缺少提取码"' in fn and 'status: "missing_pwd"' in fn
    assert 'label: "可能失效"' in fn
    assert 'tone: SOURCE_HEALTH_BAD_STATUSES.includes(key) ? "bad" : "warn"' in fn
    assert 'label: "未检测"' in fn and 'tone: "unchecked"' in fn
    assert "healthy: true" in fn and "risk: true" in fn
    assert "SOURCE_HEALTH_RISK_STATUSES.includes(key)" in fn

    assert '已优先选择更健康的下载源' in source
    assert '当前来源可能失效，建议切换到：' in source
    assert '"data-source-health-hint"' in source
    assert 'showSourceHealthAutoHint ? "auto" : (showSourceHealthSwitchHint ? "switch" : "")' in source


def test_missing_pwd_status_is_known_risk_source(source: str) -> None:
    """Web 1.85.2 新增 missing_pwd：合法且为风险源，不能落进「未检测」未知兜底。"""
    assert "missing_pwd" in catalog_health_client.HEALTH_STATUSES, "后端状态白名单缺 missing_pwd"
    fn = _top_level_block(source, "sourceHealthStatusMeta")
    assert 'if (key === "missing_pwd")' in fn, "missing_pwd 必须有显式映射分支"
    assert (
        'return { status: "missing_pwd", label: "缺少提取码", tone: "bad", healthy: false, risk: true };'
        in fn
    ), "missing_pwd 应映射为「缺少提取码」红色风险源（非健康、可触发自动选源）"
    bad = re.search(r"const SOURCE_HEALTH_BAD_STATUSES = \[([^\]]*)\];", source)
    assert bad, "缺少 SOURCE_HEALTH_BAD_STATUSES"
    assert '"missing_pwd"' in bad.group(1), "missing_pwd 必须进入 BAD_STATUSES（tone=bad）"
    # 未知状态仍走「未检测」兜底，而不是被误当成 missing_pwd。
    assert 'return { status: "unchecked", label: "未检测", tone: "unchecked", healthy: false, risk: false };' in fn


def test_auto_pick_only_when_default_risky_and_no_manual_selection(source: str, detail_source: str) -> None:
    fn = _top_level_block(source, "sourceHealthAutoPick")
    assert "options.length < 2" in fn, "单源不自动切换"
    assert "sourceHealthStatusMeta(first && first.status).risk" in fn, "仅当默认源为可能失效才考虑切换"
    assert ".healthy" in fn, "替代源必须是 ok / alive_pwd_unverified"
    assert "index = 1" in fn, "只从其他源中找第一个健康源"

    assert "if (!providerTouchedRef.current) {" in detail_source, "用户已手选时不得自动改选"
    assert "const autoPick = sourceHealthAutoPick(providerOptions, entries);" in detail_source
    click_match = re.search(r"const handleSelectProvider = \(option\) => \{[\s\S]*?\n    \};", detail_source)
    assert click_match, "找不到 GameDetailModal 内的 handleSelectProvider"
    click_fn = click_match.group(0)
    assert "providerTouchedRef.current = true;" in click_fn, "手动点选必须置位 touched"
    assert "setHealthAutoPicked(false);" in click_fn
    assert "setSelectedProviderId(" in click_fn
    assert "onClick: () => handleSelectProvider(option)" in detail_source, "源按钮点击要走手动选择 handler"


def test_auto_pick_hint_only_after_loaded_and_healthy_alternative(source: str) -> None:
    assert "sourceHealthStateCurrent = !sourceHealthState.gameId || String(sourceHealthState.gameId || \"\") === detailGameId" in source, (
        "切游戏时旧健康状态不能短暂串到新游戏按钮上"
    )
    assert "showSourceHealthAutoHint = Boolean(sourceHealthStateCurrent && sourceHealthState.loaded && healthAutoPicked" in source
    assert "showSourceHealthSwitchHint = Boolean(sourceHealthStateCurrent && sourceHealthState.loaded && activeSourceHealthView && activeSourceHealthView.risk && healthySourceAlternatives.length)" in source
    assert "healthySourceAlternatives" in source
    assert "activeSourceHealthView" in source
    assert "未检测" in source  # no record → not risk → no auto switch


def test_install_still_uses_active_provider_and_is_not_blocked_by_health(source: str, detail_source: str) -> None:
    assert "onClick: () => props.onInstall(activeProvider)" in detail_source
    assert "disabled: props.busy || props.installed" in detail_source, "安装禁用条件不应包含健康状态"
    assert "onClick: () => handleSelectProvider(option)" in detail_source
    detail_no_health = detail_source.replace("sourceHealth", "").replace("health", "")
    assert "props.onInstall(activeProvider)" in detail_no_health
    # 旧源选择/收藏/隐藏/退出保持原样。
    for text in ("选择此源", "已选择", "已收藏", "已安装", "取消隐藏", "退出"):
        assert text in detail_source, f"原有详情操作文案缺失：{text}"


# ---------------------------------------------------------------------------
# 3) 渲染标签 / 时间 / i18n-skip / CSS
# ---------------------------------------------------------------------------


def test_health_labels_time_and_skip_attributes(source: str, detail_source: str) -> None:
    for label in ("链接正常", "提取码未验证", "可能失效", "未检测", "检测中..."):
        assert label in source, f"详情页缺少健康标签文案：{label}"
    assert '"检测中..."' in detail_source, "详情页加载中必须显示检测中..."
    assert 'className: "fdc-source-health fdc-source-health-" + sourceTone' in detail_source
    assert '"data-source-health": sourceStatusKey' in detail_source
    assert "最近检测" in detail_source
    assert "formatSourceHealthCheckedAt" in detail_source

    time_fn = _top_level_block(source, "formatSourceHealthCheckedAt")
    for token in ("new Date(text)", "getMonth()", "getDate()", "getHours()", "getMinutes()"):
        assert token in time_fn, f"时间短格式缺少 {token}"
    assert "Number.isNaN(date.getTime())" in time_fn

    # 动态时间 / provider_label 必须跳过 i18n 自动翻译。
    assert detail_source.count('"data-fdc-i18n-skip": "1"') >= 2, "时间与提示里的 provider_label 需要 i18n-skip"
    assert '"data-fdc-i18n-skip": "1", children: sourceCheckedText' in detail_source
    assert '"data-fdc-i18n-skip": "1", children: sourceHealthHintKind === "auto"' in detail_source

    # 不渲染 error/url：详情只消费 server/status/checked_at，入口响应过滤只保留白名单字段。
    for field in ("error", "url", "report_url", "pwd"):
        assert f"healthItem.{field}" not in detail_source, f"不应渲染服务端 {field} 字段"
        assert f"sourceView.{field}" not in detail_source
    entries_fn = _top_level_block(source, "sourceHealthEntriesFromResponse")
    assert "item.server" in entries_fn and "item.status" in entries_fn


def test_new_i18n_entries_exist_and_are_english(en_source: str) -> None:
    for key, expected in NEW_I18N_KEYS.items():
        value = _en_value(en_source, key)
        assert value is not None, f"英文词典缺少新词条：{key}"
        assert value.strip(), f"英文词条为空：{key}"
        assert not CJK_RE.search(value), f"英文词条仍含中文：{key} → {value}"
        assert value == expected, f"词条失配：{key} → {value}"


def test_inline_css_has_source_health_styles(source: str) -> None:
    css_match = re.search(r"const LIBRARY_CSS = `([\s\S]*?)`;", source)
    assert css_match, "找不到 LIBRARY_CSS"
    css = css_match.group(1)
    for selector in (
        ".fdc-source-health-row",
        ".fdc-source-health {",
        ".fdc-source-health::before",
        ".fdc-source-health-ok",
        ".fdc-source-health-warn",
        ".fdc-source-health-bad",
        ".fdc-source-health-unchecked",
        ".fdc-source-health-checking",
        ".fdc-source-health-time",
        ".fdc-source-health-hint",
        ".fdc-source-health-hint-auto",
        ".fdc-source-health-hint-switch",
    ):
        assert selector in css, f"内联 CSS 缺少 {selector}"


# ---------------------------------------------------------------------------
# 4) 行为 harness（Node + TypeScript）
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not HARNESS.is_file(), reason="tests/ui/link_health_harness.cjs missing")
def test_link_health_behaviour_harness() -> None:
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
            "link health UI harness failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert "LINK_HEALTH_UI_HARNESS_OK" in result.stdout, result.stdout
    assert result.stdout.count("PASS ") >= 7, result.stdout
    for needle in (
        "health labels + auto-pick",
        "manual selection before health arrives wins",
        "unchecked / failures silent",
        "game switch race + unmount ignored",
        "pure helpers",
        "single-provider fallback",
        "health timeout",
    ):
        assert needle in result.stdout, f"harness 未覆盖场景：{needle}\n{result.stdout}"
