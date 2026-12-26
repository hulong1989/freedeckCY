"""天翼安装流程前端超时静态契约（v0.58.31 复审）。

天翼 resolver 现在可能 BFS 多目录（最多 120 目录 × 40 页），`start_install` 还会重新
resolve；旧 30s 前端超时会在后端仍在创建任务时提前报失败，且后端之后仍可能把任务
建出来。这里锁定：

1. prepare / start 超时常量分别 >= 90s / 120s，且 withTimeout 使用常量（旧 30000 移除）；
2. start 成功/失败（含超时）后都会静默刷新任务列表，保留「任务」页签查看/手动刷新；
3. 百度扫码 poll 总超时提高到 >= 60s（最坏 8+16+15+8≈47s）。
"""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"


def _source() -> str:
    assert INDEX_TSX.is_file(), f"缺少 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


def _const_int(source: str, name: str) -> int:
    match = re.search(rf"^const {re.escape(name)} = (\d+);", source, re.MULTILINE)
    assert match, f"src/index.tsx 缺少常量 {name}"
    return int(match.group(1))


def _function_block(source: str, name: str) -> str:
    start = source.find(f"function {name}(")
    assert start != -1, f"找不到 function {name}"
    rest = source[start + 1 :]
    nxt = re.search(r"^function ", rest, re.MULTILINE)
    return source[start : start + 1 + nxt.start()] if nxt else source[start:]


def test_install_timeout_constants_raise_to_cover_multi_dir_resolve() -> None:
    source = _source()
    prepare = _const_int(source, "TIANYI_INSTALL_PREPARE_TIMEOUT_MS")
    start = _const_int(source, "TIANYI_INSTALL_START_TIMEOUT_MS")
    assert prepare >= 90000, f"prepare 超时至少 90s（实际 {prepare}）"
    assert start >= 120000, f"start 超时至少 120s（实际 {start}）"


def test_prepare_and_start_use_new_constants_not_30s() -> None:
    source = _source()
    assert (
        'withTimeout(prepareTianyiInstall({ game_id: item.game_id }), TIANYI_INSTALL_PREPARE_TIMEOUT_MS, "生成安装计划超时")'
        in source
    ), "prepare 必须走 TIANYI_INSTALL_PREPARE_TIMEOUT_MS（>=90s）"
    assert (
        'withTimeout(startTianyiInstall({ game_id: item.game_id }), TIANYI_INSTALL_START_TIMEOUT_MS, "启动安装超时")'
        in source
    ), "start 必须走 TIANYI_INSTALL_START_TIMEOUT_MS（>=120s）"
    assert "prepareTianyiInstall({ game_id: item.game_id }), 30000" not in source, "旧的 prepare 30s 超时应移除"
    assert "startTianyiInstall({ game_id: item.game_id }), 30000" not in source, "旧的 start 30s 超时应移除"


def test_start_timeout_keeps_task_list_refreshable() -> None:
    source = _source()
    block = _function_block(source, "LibraryPage")
    assert "const onPrepareInstall = SP_REACT.useCallback(async (item) => {" in block
    # 超时后后端可能已建任务：start 成功与 catch（超时）都静默刷新任务列表。
    start_call = block[block.index("startTianyiInstall({ game_id: item.game_id })") :]
    start_call = start_call[: start_call.index("onCancel: () => { }")] if "onCancel: () => { }" in start_call else start_call
    assert start_call.count("void loadTasks(true);") >= 2, (
        "start 成功与超时 catch 都应调用 loadTasks(true)，让任务页签/顶部任务数能反映后端已建任务"
    )
    assert "}, [beginBusy, endBusy, loadTasks]);" in block, "onPrepareInstall 依赖需包含 loadTasks"
    # 任务页签仍保留手动/轮询刷新（不因超时改动被移除）。
    assert 'if (tab !== "tasks")' in block, "任务页签轮询 effect 应保留"
    assert "await loadTasks(false);" in block, "顶部刷新在任务页签仍应走 loadTasks(false)"
    assert "onRetry: () => void loadTasks(false)" in block, "任务页签的重试/刷新入口应保留"


def test_baidu_poll_timeout_raised_for_worst_case_backend_exchange() -> None:
    source = _source()
    timeout = _const_int(source, "BAIDU_QR_POLL_TIMEOUT_MS")
    assert timeout >= 60000, (
        f"百度 poll 超时需 >=60s 才能覆盖 8s unicast + 16s 换 BDUSS + 15s fallback + 8s auth hop（实际 {timeout}）"
    )
    assert 'withTimeout(pollBaiduQrLogin(), BAIDU_QR_POLL_TIMEOUT_MS, "轮询百度扫码状态超时")' in source
