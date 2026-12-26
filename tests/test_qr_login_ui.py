"""扫码登录 UI / 登录桥接静态契约与 Node harness。

纯离线：静态解析 ``src/index.tsx`` / ``login_bridge.js`` / ``i18n.en.ts``，
并在有 node + typescript 时运行三个行为 harness：

- ``tests/ui/qr_login_harness.cjs``：QrLoginPanel（Quark / Xunlei QAM 扫码面板）
- ``tests/ui/baidu_qr_harness.cjs``：SettingsPage 的百度扫码 + 天翼扫码入口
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
    assert "QR_LOGIN_POLL_TIMEOUT_MS" in source and "withTimeout(pollCall({}), QR_LOGIN_POLL_TIMEOUT_MS" in source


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
    _run_harness(QR_HARNESS, "QR_LOGIN_UI_HARNESS_OK", 9)


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not BAIDU_HARNESS.is_file(), reason="tests/ui/baidu_qr_harness.cjs missing")
def test_baidu_qr_behaviour_harness() -> None:
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/index.tsx)")
    _run_harness(BAIDU_HARNESS, "BAIDU_QR_UI_HARNESS_OK", 9)


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not BRIDGE_HARNESS.is_file(), reason="tests/ui/login_bridge_harness.cjs missing")
def test_login_bridge_behaviour_harness() -> None:
    _run_harness(BRIDGE_HARNESS, "LOGIN_BRIDGE_UI_HARNESS_OK", 6)
