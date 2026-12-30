"""扫码登录 UI / 登录桥接静态契约与 Node harness。

纯离线：静态解析 ``src/index.tsx`` / ``login_bridge.js`` / ``i18n.en.ts``，
并在有 node + typescript 时运行三个行为 harness：

- ``tests/ui/qr_login_harness.cjs``：QrLoginPanel（天翼 / Quark / Xunlei QAM 扫码面板）
- ``tests/ui/baidu_qr_harness.cjs``：SettingsPage 百度扫码 + 天翼原生扫码接线 +
  Quark/Xunlei section 登录后健康校验
- ``tests/ui/login_bridge_harness.cjs``：天翼本地登录桥接页

这些测试锁定本轮已复现并修复的回归：
1. QrLoginPanel 只在 ``waiting`` 轮询 → ``scanned`` 后停止轮询；单次 poll 失败即失败；
   轮询超时 15s 小于后端成功换票最坏耗时；成功不显示 account；取消/双击竞态。
2. 百度 poll 响应不带 ``qr_data_url`` 时整包替换 state → 二维码在第一次轮询后消失。
   百度 15s poll 超时小于后端 8+16+15s 最坏耗时；取消/退出不取消在途二维码；
   ``qrcode_url`` fallback 只是不可点文本。
3. 登录桥接页 ``visibilitychange`` hidden / ``pagehide`` 会 ``/qr/stop`` 误杀会话；
   ``setInterval`` 轮询会在长 poll 时堆积并发请求。
4. 天翼账号页缺少扫码登录入口（只能在 QAM 主页登录按钮打开外链）。

本轮新增覆盖：
5. 天翼账号区主路径改为 QAM 原生 QrLoginPanel（bridge 仅作备用小按钮）；主面板「登录」
   也不再打开桥接页；base64 图片不依赖本地端口；running→waiting/scanned、expired 与
   expires_at 本地兜底、取消/重试/session_id/快速连点均已锁定。
6. 扫码成功后刷新登录态；健康校验默认仅手动触发（天翼保留自动只读 health）；
   限流/暂不可用用黄色中性提示，不显示成登录失效。
7. main.py 新增天翼 QR RPC wrappers 的单测见 ``tests/test_tianyi_qr_login_rpc.py``。
8. 复审竞态：天翼 health epoch（注销/重扫/手动检查）与夸克/迅雷 onQrSuccess generation
   守卫；QrLoginPanel 卸载时带 session_id 取消仍在 waiting/scanned 的会话。
9. 百度轮询：waiting 1000ms / scanned 500ms（旧 5s 会让确认票据 v 过期），
   stage 变化重置定时器 + 同步 in-flight busy seq 守卫跳过在飞 tick。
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
BRIDGE_JS = REPO_ROOT / "defaults" / "tianyi_library_ui" / "login_bridge.js"
QR_HARNESS = REPO_ROOT / "tests" / "ui" / "qr_login_harness.cjs"
BAIDU_HARNESS = REPO_ROOT / "tests" / "ui" / "baidu_qr_harness.cjs"
BRIDGE_HARNESS = REPO_ROOT / "tests" / "ui" / "login_bridge_harness.cjs"


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def bridge_source() -> str:
    assert BRIDGE_JS.is_file(), f"缺少 {BRIDGE_JS}"
    return BRIDGE_JS.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def en_source() -> str:
    assert I18N_EN.is_file(), f"缺少 {I18N_EN}"
    return I18N_EN.read_text(encoding="utf-8")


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
    candidates.extend([Path("/tmp/fdc-build/node_modules/typescript"), Path("/private/tmp/fdc-build/node_modules/typescript")])
    for candidate in candidates:
        if (candidate / "lib" / "typescript.js").is_file() or (candidate / "package.json").is_file():
            return True
    return False


NODE = _find_node()


# ---------------------------------------------------------------------------
# 1) QrLoginPanel（src/index.tsx）静态契约
# ---------------------------------------------------------------------------


def test_qr_login_panel_constants_and_poll_stages(source: str) -> None:
    stages = re.search(r"const QR_LOGIN_POLL_CONTINUE_STAGES = \[([^\]]*)\];", source)
    assert stages, "缺少 QR_LOGIN_POLL_CONTINUE_STAGES"
    assert set(re.findall(r'"([^"]+)"', stages.group(1))) == {"waiting", "scanned"}, (
        "QrLoginPanel 必须把 waiting 与 scanned 都视为继续轮询"
    )
    timeout = re.search(r"const QR_LOGIN_POLL_TIMEOUT_MS = (\d+);", source)
    assert timeout, "缺少 QR_LOGIN_POLL_TIMEOUT_MS"
    assert int(timeout.group(1)) >= 30000, "poll 超时必须覆盖后端成功换票最坏耗时（夸克 12+12s / 迅雷 12+5s）"
    failures = re.search(r"const QR_LOGIN_POLL_FAILURE_LIMIT = (\d+);", source)
    assert failures, "缺少 QR_LOGIN_POLL_FAILURE_LIMIT"
    assert 2 <= int(failures.group(1)) <= 5, "单次轮询失败不应立即杀二维码，需有 2–5 次重试阈值"


def test_qr_login_panel_effect_uses_polling_stage_helper(source: str) -> None:
    assert "function isQrLoginPollingStage(stage)" in source
    effect = re.search(
        r"SP_REACT\.useEffect\(\(\) => \{\s*if \(!isQrLoginPollingStage\(qr\.stage\)\)\s*return undefined;.*?\}, \[qr\.stage, pollTick, poll\]\);",
        source,
        re.S,
    )
    assert effect, "轮询 effect 必须用 isQrLoginPollingStage（waiting/scanned）判断，而不是只判断 waiting"
    assert "if (qr.stage !== \"waiting\")" not in source, "旧的 waiting-only 轮询判断应移除"
    assert "QR_LOGIN_POLL_TIMEOUT_MS" in source and "withTimeout(pollCall(pollPayload), QR_LOGIN_POLL_TIMEOUT_MS" in source
    assert "const pollPayload = sessionId ? { session_id: sessionId } : {};" in source, (
        "天翼扫码需把 session_id 传给 poll wrapper；Quark/Xunlei 没有 session_id 时仍传 {}"
    )


def test_qr_login_panel_race_guards_and_account(source: str) -> None:
    panel = source[source.index("function QrLoginPanel(") : source.index("function XunleiLoginSection()")]
    for token in ("startBusyRef", "cancelBusyRef", "pollBusySeqRef", "pollSeqRef", "pollFailuresRef", "startedLoggedInRef"):
        assert token in panel, f"QrLoginPanel 缺少竞态/重试守卫 {token}"
    assert "cancelling" in panel and "取消中..." in panel, "取消 RPC 在飞时需禁用开始并显示取消中..."
    assert "qr.account" in panel, "成功态必须展示 account（Quark/Xunlei 成功 payload 自带 account）"
    assert "setQr((current) => ({ ...current, message: \"扫码状态查询失败，正在重试...\" }))" in panel, (
        "瞬态轮询失败需保留当前二维码与 stage，仅提示重试"
    )
    assert "pollBusySeqRef.current === seq" in panel, "poll busy 必须按会话序号隔离，旧 poll 不能阻塞新会话轮询"
    assert "if (next.stage === \"idle\")" in panel, "需处理后端 success 后 idle 的恢复/会话失效"


# ---------------------------------------------------------------------------
# 2) 百度扫码 UI 静态契约
# ---------------------------------------------------------------------------


def test_baidu_qr_constants_and_merge(source: str) -> None:
    timeout = re.search(r"const BAIDU_QR_POLL_TIMEOUT_MS = (\d+);", source)
    assert timeout, "缺少 BAIDU_QR_POLL_TIMEOUT_MS"
    assert int(timeout.group(1)) >= 60000, "百度 poll 超时需覆盖 8s 长轮询 + 16s 换 BDUSS + 15s fallback + 8s auth hop（约 47s）"
    failures = re.search(r"const BAIDU_QR_POLL_FAILURE_LIMIT = (\d+);", source)
    assert failures and 2 <= int(failures.group(1)) <= 5
    assert 'const result = await withTimeout(pollBaiduQrLogin(), BAIDU_QR_POLL_TIMEOUT_MS, "轮询百度扫码状态超时");' in source
    assert "setBaiduQr((current) => ({ ...current, ...next }))" in source, (
        "waiting/scanned poll 响应不带 qr_data_url；必须合并而非整包替换，否则二维码第一次轮询后消失"
    )
    assert "baiduQrPollBusySeqRef" in source and "baiduQrSeqRef" in source, "百度轮询需按会话序号防迟到响应"
    assert "baiduQrStartBusyRef" in source, "百度 start 需 ref 防双击"
    assert 'await cancelBaiduQrLogin();' in source, "退出百度网盘时需取消在途扫码会话"
    assert "openExternalUrl(String(baiduQr.qrcode_url || \"\"))" in source, "qrcode_url fallback 必须可点击打开"
    assert "打开二维码链接" in source


def test_baidu_qr_poll_schedule_and_inflight_guard(source: str) -> None:
    """百度确认票据仅约 2s：waiting 1s / scanned 500ms 连续轮询 + 同步 in-flight 守卫。"""
    assert "const BAIDU_QR_POLL_TIMEOUT_MS = 70000;" in source, "百度 withTimeout 保持 70s（覆盖后端 ~20s 长轮询）"
    assert "const BAIDU_QR_POLL_INTERVAL_MS = 1000;" in source, "Baidu waiting 轮询应约 1s，不再 5s"
    assert "const BAIDU_QR_POLL_SCANNED_INTERVAL_MS = 500;" in source, "Baidu scanned 后应切 500ms 快速轮询"
    helper = source[source.index("function baiduQrPollIntervalMs(stage)"): source.index("const HEALTH_TRANSIENT_PATTERN")]
    assert 'String(stage || "") === "scanned" ? BAIDU_QR_POLL_SCANNED_INTERVAL_MS : BAIDU_QR_POLL_INTERVAL_MS' in helper
    assert "Math.max(5, Number(baiduQr.interval || 5)) * 1000" not in source, "旧的 5s 百度轮询必须移除"
    effect_start = source.index('SP_REACT.useEffect(() => {\n        if (baiduQr.stage !== "waiting" && baiduQr.stage !== "scanned")')
    effect_end = source.index("const onStartBaiduQr = SP_REACT.useCallback", effect_start)
    effect = source[effect_start:effect_end]
    assert "baiduQr.interval" not in effect, "百度轮询不再使用旧 interval=5s"
    assert "const pollIntervalMs = baiduQrPollIntervalMs(baiduQr.stage);" in effect
    assert "const timer = window.setInterval(async () => {" in effect
    assert "}, pollIntervalMs);" in effect
    assert "if (baiduQrPollBusySeqRef.current === seq)" in effect, "百度轮询必须同步跳过在飞 tick（防止 8–20s 长轮询堆积）"
    assert "baiduQrPollBusySeqRef.current = seq;" in effect
    assert "baiduQrPollBusySeqRef.current = 0;" in effect
    assert "window.clearInterval(timer);" in effect
    assert "[baiduQr.stage, refreshSettings]" in effect, "stage 变化必须重建 interval（waiting→scanned 重置到 500ms）"
    assert 'withTimeout(pollBaiduQrLogin(), BAIDU_QR_POLL_TIMEOUT_MS, "轮询百度扫码状态超时")' in effect


def test_tianyi_account_tab_login_entry(source: str) -> None:
    assert 'if (!login.logged_in)' in source or "!login.logged_in ?" in source
    assert "const onOpenTianyiLogin = SP_REACT.useCallback(async () => {" in source
    assert "getTianyiLoginUrl()" in source
    assert "扫码登录天翼云盘" in source
    assert "openExternalUrl(result.url || result.data?.url || \"\");" in source
    assert "onOpenTianyiLogin" in source[source.index("const tabs = SP_REACT.useMemo") : source.index("const focusSettingsTabRow")], (
        "onOpenTianyiLogin 必须接入 tabs useMemo 依赖"
    )
    assert "const refreshLoginState = SP_REACT.useCallback(async () => {" in source
    assert 'window.addEventListener("focus", refreshOnReturn);' in source, "从外链登录桥接页返回设置页需自动刷新登录态"
    assert 'document.addEventListener("visibilitychange", refreshOnReturn);' in source
    assert "setLogin(result.data.login || EMPTY_STATE.login);" in source
    assert "setBaiduWebLogin(result.data.baidu_login || EMPTY_BAIDU_WEB_STATE);" in source


def test_tianyi_native_qr_ui_contract(source: str) -> None:
    """天翼主路径必须是 QAM 原生二维码面板；原桥接页只保留为备用入口。"""
    for callable_name in (
        "start_tianyi_qr_login",
        "poll_tianyi_qr_login",
        "stop_tianyi_qr_login",
        "get_tianyi_qr_login_image",
        "check_tianyi_login_health",
    ):
        assert f'callable("{callable_name}")' in source, f"缺少天翼扫码 RPC 绑定: {callable_name}"
    for local_name in (
        "startTianyiQrLogin",
        "pollTianyiQrLogin",
        "cancelTianyiQrLogin",
        "getTianyiQrLoginImage",
        "checkTianyiLoginHealth",
    ):
        assert local_name in source, f"缺少天翼扫码 callable: {local_name}"

    account_start = source.index('title: "\\u5929\\u7FFC\\u4E91\\u8D26\\u53F7"')
    account_end = source.index('title: "\\u767E\\u5EA6\\u7F51\\u76D8\\uFF08\\u626B\\u7801\\u767B\\u5F55\\uFF09"', account_start)
    account = source[account_start:account_end]
    assert "SP_JSX.jsx(QrLoginPanel, { appLabel: \"天翼云盘 App\"" in account, "天翼账号区必须渲染原生 QrLoginPanel"
    assert 'startLabel: "扫码登录天翼云盘"' in account
    assert 'retryLabel: "重新扫码"' in account
    assert "startCall: startTianyiQrLogin" in account
    assert "pollCall: pollTianyiQrLogin" in account
    assert "cancelCall: cancelTianyiQrLogin" in account
    assert "imageCall: getTianyiQrLoginImage" in account
    assert "onStart: onTianyiQrStart" in account and "onSuccess: onTianyiQrSuccess" in account
    assert "startTimeoutMs: 40000" in account, "天翼 start 含内嵌图片抓取，超时应大于夸克/迅雷的 25s"
    assert "打开登录桥接页（备用）" in account, "原桥接页入口仍作为备用小按钮保留"
    assert "onOpenTianyiLogin" in account, "备用入口仍复用 onOpenTianyiLogin"
    assert "QrLoginPanel" in account[: account.index("打开登录桥接页（备用）")], "原生二维码面板应排在桥接备用入口之前"
    assert "检查登录状态" in account and "onCheckTianyiHealth" in account
    assert "登录态有效" in account and "登录态检查失败" in account

    success = source[source.index("const onTianyiQrSuccess = SP_REACT.useCallback"): source.index("const onCheckTianyiHealth = SP_REACT.useCallback")]
    assert "await refreshLoginState();" in success, "扫码成功后必须刷新 login 状态（账号名/已登录）"
    assert "toaster.toast({ title: \"FreedeckCY\", body: \"天翼云盘扫码登录成功\" });" in success
    assert "checkTianyiLoginHealth({})" in success, "登录后必须做在线健康校验"
    assert "setTianyiHealth(result.data)" in success and "setTianyiHealth({ ok: false" in success

    tabs = source[source.index("const tabs = SP_REACT.useMemo") : source.index("const focusSettingsTabRow")]
    for dep in ("tianyiHealth", "checkingTianyiHealth", "onCheckTianyiHealth", "onTianyiQrStart", "onTianyiQrSuccess"):
        assert dep in tabs, f"天翼扫码新增状态/回调必须接入 tabs useMemo 依赖: {dep}"


def test_qr_panel_tianyi_extensions(source: str) -> None:
    """QrLoginPanel 支持天翼所需的 base64 图片、过期兜底、running 归一与重试文案。"""
    panel = source[source.index("function QrLoginPanel("): source.index("function XunleiLoginSection()")]
    for token in (
        "imageCall",
        "loadQrImage",
        "qr_data_url",
        "imageLoading",
        "imageError",
        "二维码加载中...",
        "二维码图片加载失败，请重试",
        "二维码已过期，请重新获取二维码",
        "sessionIdRef",
        "重新扫码",
        "startLabel",
        "retryLabel",
        "autoStart",
        "startTimeoutMs",
        "activeSessionRef",
        "cancelCallRef",
    ):
        assert token in panel, f"QrLoginPanel 缺少天翼 extensions 字段/文案: {token}"
    assert "function normalizeQrLoginPayload(data)" in source
    normalizer = source[source.index("function normalizeQrLoginPayload(data)"): source.index("function qrLoginImageSource(state)")]
    assert 'rawStage === "running"' in normalizer and 'reason === "await_confirm" ? "scanned" : "waiting"' in normalizer
    assert 'rawStage === "completed"' in normalizer and 'stage = "success"' in normalizer
    assert 'rawStage === "failed"' in normalizer and 'stage = "expired"' in normalizer
    assert 'rawStage === "stopped"' in normalizer
    assert "function mergeQrLoginState(current, next)" in source
    merge = source[source.index("function mergeQrLoginState(current, next)"): source.index("function QrLoginPanel(")]
    assert "!incoming.qr_svg && !incoming.qr_data_url && !incoming.qr_image" in merge
    assert "merged.qr_data_url = prev.qr_data_url || \"\";" in merge, "poll 响应不带图片时必须保留 start 的 data URL"
    assert "if (next.stage === \"success\")" in panel
    assert "notifyQrLoginSuccess(onSuccess)" in panel, "start/poll 成功都只触发一次 onSuccess 回调"
    assert "const nextSessionId = String(next.session_id || \"\");" in panel
    assert "const expiryTimer = setTimeout(() => {" in panel
    assert "if (expiryTimer && typeof expiryTimer.unref === \"function\")" in panel, "过期定时器需 unref，避免测试/卸载后挂住"
    assert "session_id: expiredSessionId" in panel, "自动过期后用带 session_id 的 cancel 清理后端会话"
    assert "const activeSessionRef = SP_REACT.useRef(false);" in panel
    assert "const cancelCallRef = SP_REACT.useRef(cancelCall);" in panel
    assert "if (activeSessionRef.current) {" in panel, "卸载 cleanup 应只对仍在 waiting/scanned 的会话发 stop"
    assert "cancelFn({ session_id: sessionId })" in panel, "卸载 cleanup 需带 session_id 调 cancel（避免天翼会话常驻）"
    assert "orphanSessionId" in panel, "start 在飞期间卸载也需清理已创建的后端会话"
    assert "activeSessionRef.current = isQrLoginPollingStage(next.stage);" in panel


def test_main_panel_login_uses_native_qr(source: str) -> None:
    """主面板「登录」也不再打开外部桥接页：展开 QAM 原生 QrLoginPanel 并自动取码。"""
    content = source[source.index("function Content()"): source.index("function formatCommentTime(")]
    assert "const onLogin = SP_REACT.useCallback(() => {" in content
    assert "setTianyiQrOpen(true);" in content
    assert "getTianyiLoginUrl()" not in content, "主面板登录不得再请求外部登录桥接页"
    assert "openExternalUrl(" not in content, "主面板登录不得再打开外部浏览器"
    assert "autoStart: true" in content, "主面板展开 QR 面板后应自动获取二维码（一次点击直达）"
    assert "startCall: startTianyiQrLogin" in content and "imageCall: getTianyiQrLoginImage" in content
    assert "onSuccess: onMainTianyiQrSuccess" in content
    main_success = content[content.index("const onMainTianyiQrSuccess = SP_REACT.useCallback"): content.index("const onOpenLibrary = SP_REACT.useCallback")]
    assert "await syncState();" in main_success, "主面板扫码成功后需刷新面板 login 状态"
    assert "checkTianyiLoginHealth({})" in main_success, "主面板扫码成功后需做在线健康校验"
    assert "天翼云盘扫码登录成功" in main_success
    assert "if (state.login.logged_in)" in content, "登录成功后收起主面板 QR 面板"
    assert "const mainTianyiHealthEpochRef = SP_REACT.useRef(0);" in content
    assert "mainTianyiHealthEpochRef.current += 1;" in content, "重新登录/卸载需递增主面板 epoch"
    assert "const epoch = ++mainTianyiHealthEpochRef.current;" in main_success
    assert main_success.count("epoch !== mainTianyiHealthEpochRef.current") >= 2, (
        "主面板在途 health 必须在 epoch 匹配时才落地"
    )


def test_health_checks_manual_only_except_tianyi(source: str) -> None:
    """扫码成功后只保留 toast + 刷新登录态；Baidu/Quark/Xunlei 不再自动请求 health（Tianyi 保留）。"""
    settings = source[source.index("function SettingsPage()"): source.index("function LibraryPage(")]
    baidu_success = settings[settings.index('if (next.stage === "success") {'): settings.index("if (next.stage === \"waiting\" || next.stage === \"scanned\")", settings.index('if (next.stage === "success") {'))]
    assert "checkBaiduWebHealth()" not in baidu_success, "百度扫码成功不得自动打 health（405/限流/风控）"
    assert "setBaiduHealth(" not in baidu_success
    assert "await refreshSettings();" in baidu_success
    assert 'toaster.toast({ title: "FreedeckCY", body: "百度网盘扫码登录成功" });' in baidu_success
    assert 'setBaiduQr({ stage: "idle" });' in baidu_success
    baidu_check = settings[settings.index("const onCheckBaiduHealth = SP_REACT.useCallback"): settings.index("const onCheckUpdate = SP_REACT.useCallback")]
    assert "checkBaiduWebHealth()" in baidu_check, "百度健康检查只由用户点「检查登录状态」触发"

    xunlei = source[source.index("function XunleiLoginSection()"): source.index("function QuarkLoginSection()")]
    quark = source[source.index("function QuarkLoginSection()"): source.index("function WebSaveVaultPanel(")]
    for label, section, start_marker, end_marker, health_call in (
        ("Xunlei", xunlei, "const onQrSuccess = SP_REACT.useCallback", "const configured = Boolean", "checkXunleiLoginHealth({})"),
        ("Quark", quark, "const onQrSuccess = SP_REACT.useCallback", "const loggedIn = Boolean", "checkQuarkLoginHealth({})"),
    ):
        success = section[section.index(start_marker): section.index(end_marker)]
        assert health_call not in success, f"{label} 扫码成功不得自动请求 health（避免刚换票触发 405/限流）"
        assert "setHealth(" not in success and "setError(" not in success, f"{label} 扫码成功不得自动写 health/error"
        assert 'toaster.toast({ title: "FreedeckCY", body: "扫码登录成功" });' in success
        assert "await load(generation);" in success, f"{label} 扫码成功后仍需刷新登录态"
        assert "generation !== healthSeqRef.current" in success, f"{label} 扫码成功后的 load 仍需 generation 守卫"
    for label, section, health_call in (
        ("Xunlei", xunlei, "checkXunleiLoginHealth({})"),
        ("Quark", quark, "checkQuarkLoginHealth({})"),
    ):
        check = section[section.index("const check = SP_REACT.useCallback"): section.index("const clear = SP_REACT.useCallback")]
        assert health_call in check, f"{label} 手动检查仍需调用 {health_call}"
    tianyi_success = settings[settings.index("const onTianyiQrSuccess = SP_REACT.useCallback"): settings.index("const onCheckTianyiHealth = SP_REACT.useCallback")]
    assert "checkTianyiLoginHealth({})" in tianyi_success, "天翼保留自身只读 health（用户未报）"
    for marker in ("检查天翼云登录状态超时", "天翼云盘扫码登录成功"):
        assert marker in settings, f"缺少天翼登录后校验/刷新相关文案: {marker}"


def test_tianyi_health_epoch_and_busy_guards(source: str) -> None:
    """天翼 health 必须受 epoch 保护：注销/重扫/新扫码会作废在途结果，手动检查用 ref 防连点。"""
    settings = source[source.index("function SettingsPage()"): source.index("function Content()")]
    assert "const tianyiHealthEpochRef = SP_REACT.useRef(0);" in settings
    assert "const tianyiHealthBusyRef = SP_REACT.useRef(false);" in settings
    success = settings[settings.index("const onTianyiQrSuccess = SP_REACT.useCallback"): settings.index("const onCheckTianyiHealth = SP_REACT.useCallback")]
    assert "const epoch = ++tianyiHealthEpochRef.current;" in success
    assert success.count("epoch !== tianyiHealthEpochRef.current") >= 2, (
        "onTianyiQrSuccess 的 refresh 后/health 后/失败分支都要校验 epoch"
    )
    assert "void refreshLoginState();" in success, "epoch 失效后应重新同步最新登录态，避免旧刷新把 UI 留在已登录"
    manual = settings[settings.index("const onCheckTianyiHealth = SP_REACT.useCallback"): settings.index("const onOpenTianyiLogin = SP_REACT.useCallback")]
    assert "tianyiHealthBusyRef.current" in manual, "手动检查必须用 ref 同步防连点"
    assert "const epoch = ++tianyiHealthEpochRef.current;" in manual
    assert manual.count("epoch !== tianyiHealthEpochRef.current") >= 2
    start = settings[settings.index("const onTianyiQrStart"): settings.index("const onTianyiQrSuccess")]
    assert "tianyiHealthEpochRef.current += 1" in start, "新扫码开始需递增 epoch"
    clear = settings[settings.index("const onClearLogin"): settings.index("SP_REACT.useEffect(() => {", settings.index("const onClearLogin"))]
    assert "tianyiHealthEpochRef.current += 1" in clear, "注销开始必须递增 epoch"
    assert "setTianyiHealth(null)" in clear
    assert settings.count("tianyiHealthEpochRef.current += 1") >= 3, (
        "新扫码 + 注销 + login.logged_in 变 false 都应递增 epoch"
    )
    assert "login.logged_in && tianyiHealth ?" in settings, "health 结果行必须受 logged_in 控制（注销后不显示旧结果）"


def test_quark_xunlei_health_generation_guards(source: str) -> None:
    """夸克/迅雷手动 health / load 仍有 generation 守卫；onQrSuccess 不再自动 health。"""
    xunlei = source[source.index("function XunleiLoginSection()"): source.index("function QuarkLoginSection()")]
    quark = source[source.index("function QuarkLoginSection()"): source.index("function WebSaveVaultPanel(")]
    for label, section, health_call, end_marker in (
        ("Xunlei", xunlei, "checkXunleiLoginHealth({})", "const configured = Boolean"),
        ("Quark", quark, "checkQuarkLoginHealth({})", "const loggedIn = Boolean"),
    ):
        assert "const healthSeqRef = SP_REACT.useRef(0);" in section, f"{label} 缺少 health generation ref"
        assert "const load = SP_REACT.useCallback(async (generation) => {" in section, (
            f"{label} load 需支持 generation 守卫（避免旧 load 覆盖 status/error）"
        )
        assert "if (guarded && generation !== healthSeqRef.current)" in section
        success = section[section.index("const onQrSuccess = SP_REACT.useCallback"): section.index(end_marker)]
        assert "const generation = ++healthSeqRef.current;" in success
        assert "generation !== healthSeqRef.current" in success, f"{label} onQrSuccess 的 load 后仍需检查 generation"
        assert "await load(generation);" in success
        assert health_call not in success, f"{label} onQrSuccess 不再自动请求 health"
        assert "setHealth(" not in success and "setError(" not in success
        start = section[section.index("const onQrStart = SP_REACT.useCallback"): section.index("const onQrSuccess = SP_REACT.useCallback")]
        assert "healthSeqRef.current += 1;" in start, f"{label} 重新扫码开始必须递增 generation"
        assert section.count("const generation = ++healthSeqRef.current;") >= 4, (
            f"{label} save/check/clear/onQrSuccess 都需递增 generation"
        )
        check = section[section.index("const check = SP_REACT.useCallback"): section.index("const clear = SP_REACT.useCallback")]
        assert health_call in check, f"{label} 手动检查仍需调用 {health_call}"
        assert 'setHealth({ ok: false, stage: "unavailable", transient: true, message, error: message });' in check, (
            f"{label} 检查 RPC 超时/网络异常应落成「校验暂不可用」而不是登录失效"
        )


def test_health_transient_warning_ui(source: str) -> None:
    """限流/暂不可用显示黄色中性提示，而不是红字登录失败；登录状态/账号不受影响。"""
    helper = source[source.index("const HEALTH_TRANSIENT_PATTERN"): source.index("function SettingsPage()")]
    for token in (
        "http\\s*405",
        "限流",
        "暂不可用",
        'health.stage === "unavailable"',
        "health.transient === true",
        "function isGenericHealthTransient(health)",
        'stage === "login_invalid"',
    ):
        assert token in helper, f"健康瞬态分类 helper 缺少: {token}"
    assert "isBaiduHealthTransient(baiduHealth) ?" in source, "Baidu health 结果需走瞬态分类"
    assert "登录态已保存；接口暂时限流，请稍后重试" in source
    assert "isBaiduHealthTransient(result.data)" in source, "百度手动检查 toast 也应使用中性文案"
    assert 'setBaiduHealth({ ok: false, stage: "unavailable", transient: true' in source, (
        "Baidu RPC 超时/异常应视为 unavailable，而不是登录失败"
    )
    assert "check.status === \"fail\" ? \"#ffb4a8\"" in source, "非瞬态时仍保留检查明细颜色"
    assert "const quarkHealthTransient = isGenericHealthTransient(health);" in source
    assert "const xunleiHealthTransient = isGenericHealthTransient(health);" in source
    assert "登录态已保存；校验暂不可用，请稍后重试" in source
    assert "quarkHealthTransient ? \"#ffd479\" : \"#ffb4a8\"" in source
    assert "xunleiHealthTransient ? \"#ffd479\" : \"#ffb4a8\"" in source
    assert "quarkHealthTransient ? \"登录态已保存；校验暂不可用，请稍后重试\" : `登录无效：" in source, (
        "Quark 仅在 login_invalid/明确失效时才显示「登录无效」"
    )


def test_qr_image_priority_and_baidu_svg_fallback(source: str) -> None:
    image_fn = source[source.index("function qrLoginImageSource(state)"): source.index("function mergeQrLoginState(current, next)")]
    assert "qr.qr_data_url || qr.qr_svg || qr.qr_image" in image_fn, "QrLoginPanel 图片优先 PNG data URL，再回退 qr_svg"
    merge = source[source.index("function mergeQrLoginState(current, next)"): source.index("function QrLoginPanel(")]
    assert "merged.qr_data_url = prev.qr_data_url || \"\";" in merge
    assert "!incoming.qr_svg && !incoming.qr_data_url && !incoming.qr_image" in merge
    assert "!result.data.qr_data_url && !result.data.qr_svg && !result.data.qrcode_url" in source, (
        "百度 start 校验需接受只返回 qr_svg 的兜底"
    )
    assert "baiduQr.qr_data_url || baiduQr.qr_svg ?" in source, "百度二维码优先 qr_data_url，其次 qr_svg"
    assert "src: baiduQr.qr_data_url || baiduQr.qr_svg" in source
    assert "!(baiduQr.qr_data_url || baiduQr.qr_svg) && baiduQr.qrcode_url" in source, (
        "仅无 PNG/SVG 时才展示 qrcode_url 兜底"
    )


# ---------------------------------------------------------------------------
# 3) 天翼登录桥接页静态契约
# ---------------------------------------------------------------------------


def test_bridge_never_stops_session_on_visibility_or_pagehide(bridge_source: str) -> None:
    assert "stopQrSession" not in bridge_source, "旧 stopQrSession 误杀逻辑应移除"
    assert "/api/tianyi/login/qr/stop" not in bridge_source, "桥接页不再主动 POST /qr/stop"
    vis = bridge_source[bridge_source.index('document.addEventListener("visibilitychange"') : bridge_source.index("window.addEventListener(\"pagehide\"")]
    assert "if (document.hidden)" in vis and "stopPolling();" in vis
    assert "void pollQrStatus();" in vis and "startPolling();" in vis, "恢复可见后应继续用同一会话轮询"
    pagehide = bridge_source[bridge_source.index('window.addEventListener("pagehide"'):]
    assert "stopPolling();" in pagehide
    assert "qr/stop" not in pagehide


def test_bridge_serial_polling_and_guards(bridge_source: str) -> None:
    assert "let pollInFlight = false;" in bridge_source
    assert "let pollEpoch = 0;" in bridge_source
    assert "let startingSession = false;" in bridge_source
    assert "window.setInterval(" not in bridge_source, "旧 setInterval 轮询会堆积并发请求，应改为串行 setTimeout"
    assert "window.clearTimeout(pollTimer);" in bridge_source
    assert "POLL_FAILURE_NOTICE_AT" in bridge_source and "状态查询失败，正在重试..." in bridge_source
    assert "if (startingSession) return;" in bridge_source
    assert "await_confirm" in bridge_source and "已扫码，请在手机上确认" in bridge_source
    assert "二维码加载失败，请点击刷新二维码" in bridge_source


def test_new_en_i18n_keys_present(en_source: str) -> None:
    for key in (
        "扫码状态查询失败，正在重试...",
        "扫码会话已失效，请重新获取二维码",
        "取消中...",
        "打开二维码链接",
        "扫码登录天翼云盘",
        "重新扫码",
        "二维码加载中...",
        "二维码图片加载失败，请重试",
        "二维码已过期，请重新获取二维码",
        "打开登录桥接页（备用）",
        "使用手机天翼云盘 App 扫描二维码登录；无法扫码时可使用备用网页登录。",
        "登录态有效",
        "检查天翼云登录状态超时",
        "检查天翼云登录状态失败：",
        "天翼云盘扫码登录成功",
        "登录态已保存；接口暂时限流，请稍后重试",
        "登录态已保存；校验暂不可用，请稍后重试",
    ):
        assert json.dumps(key, ensure_ascii=False) in en_source, f"新增文案缺少英文词条: {key}"


# ---------------------------------------------------------------------------
# 4) Node 行为 harness
# ---------------------------------------------------------------------------


def _run_harness(harness: Path, marker: str, min_pass: int) -> None:
    env = dict(os.environ)
    if not env.get("FDC_TYPESCRIPT_PATH"):
        env["FDC_TYPESCRIPT_PATH"] = str(REPO_ROOT / "node_modules" / "typescript")
    result = subprocess.run(
        [NODE, str(harness)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=180,
        env=env,
    )
    if result.returncode != 0:
        raise AssertionError(
            f"{harness.name} failed\n--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert marker in result.stdout, result.stdout
    assert result.stdout.count("PASS ") >= min_pass, result.stdout


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not QR_HARNESS.is_file(), reason="tests/ui/qr_login_harness.cjs missing")
def test_qr_login_panel_behaviour_harness() -> None:
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/index.tsx)")
    _run_harness(QR_HARNESS, "QR_LOGIN_UI_HARNESS_OK", 19)


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not BAIDU_HARNESS.is_file(), reason="tests/ui/baidu_qr_harness.cjs missing")
def test_baidu_qr_behaviour_harness() -> None:
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/index.tsx)")
    _run_harness(BAIDU_HARNESS, "BAIDU_QR_UI_HARNESS_OK", 19)


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not BRIDGE_HARNESS.is_file(), reason="tests/ui/login_bridge_harness.cjs missing")
def test_login_bridge_behaviour_harness() -> None:
    _run_harness(BRIDGE_HARNESS, "LOGIN_BRIDGE_UI_HARNESS_OK", 6)
