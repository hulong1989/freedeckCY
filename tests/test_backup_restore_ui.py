"""备份恢复 2.0 前端契约测试：只读恢复计划 → 两次确认 → 真正执行恢复。

背景
----
后端 ``restore_tianyi_backup`` 已经支持按 ``build_tianyi_backup_restore_plan``
生成的安全计划执行恢复（``dry_run=False``，重新校验备份包、临时文件 +
``os.replace``、失败回滚已写文件），但前端此前只有「生成恢复计划（只读）」。
本文件锁定新接线的行为契约：

1. 计划安全（``supported !== false``、无 reject / 危险警告）时「执行恢复…」可用；
   无 plan / 不安全 / 危险警告时禁用并说明；
   ``backupOverwrite`` 开关默认关闭，生成计划时透传 ``overwrite``；切换后清空旧
   plan/info 并要求重新生成；off 且跳过>0 时计划与确认弹窗给出明确“不会覆盖”提示；
2. 点击执行先弹第一次确认（路径、目标状态目录、写入/覆盖/跳过数量、冲突/警告、
   不可撤销、失败自动回滚、建议先导出），「继续」后再弹第二次确认
   （「确认恢复到当前插件状态？」「现有配置可能被覆盖」），「执行恢复」才真正调用；
3. 调用 payload 精确为
   ``{ zip_path: pathText, target_state_dir: plan.target_state_dir || "", plan, dry_run: false }``，
   ``withTimeout(..., 120000, ...)``；没有 useEffect / 挂载时自动恢复；
4. 恢复中禁用导出/检查/生成计划/再次恢复与路径输入；成功后显示动态结果字段、
   toast「备份已恢复」、重启/重载提示并清空过期 plan；失败原样内联后端错误、
   保留 plan 且重试仍走两次确认；
5. 新增的中文文案都应有对应的英文词条；
6. Node 行为 harness（``tests/ui/backup_restore_harness.cjs``，mock react/DFL/callable）
   真正挂载 ``TianyiToolsTab`` 并断言渲染树 / 弹窗 / 调用参数。
7. 顺带锁定 ``loadDownloadQueue`` 的稳定依赖 / ref 防重入，防止既有 effect 循环重拉。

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
HARNESS = REPO_ROOT / "tests" / "ui" / "backup_restore_harness.cjs"

CJK_RE = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def tab_source(source: str) -> str:
    """TianyiToolsTab 函数体（备份恢复 UI 都在这里）。"""
    start = source.find("function TianyiToolsTab(")
    assert start != -1, "src/index.tsx 中找不到 TianyiToolsTab"
    rest = source[start + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.MULTILINE)
    end = len(source) if next_decl is None else start + 1 + next_decl.start()
    return source[start:end]


@pytest.fixture(scope="session")
def en_source() -> str:
    assert I18N_EN.is_file(), f"缺少英文词典 {I18N_EN}"
    return I18N_EN.read_text(encoding="utf-8")


def _fn_source(source: str, name: str, end_marker: str) -> str:
    """从 ``function name(`` 或 ``const name =`` 截到指定结束标记。"""
    match = re.search(
        rf"(?:function\s+{re.escape(name)}\s*\(|const\s+{re.escape(name)}\s*=)[\s\S]*?{re.escape(end_marker)}",
        source,
    )
    assert match, f"找不到 {name}（结束标记 {end_marker!r}）"
    return match.group(0)


def _callback_source(tab_source: str, name: str) -> str:
    """截取 ``const name = SP_REACT.useCallback(...);`` 的完整回调体。"""
    match = re.search(
        rf"const\s+{re.escape(name)}\s*=\s*SP_REACT\.useCallback\([\s\S]*?\n    \}}, \[[^\]]*\]\);",
        tab_source,
    )
    assert match, f"找不到 useCallback {name}"
    return match.group(0)


def _en_value(en_source: str, key: str) -> str | None:
    quoted = json.dumps(key, ensure_ascii=False)
    match = re.search(re.escape(quoted) + r"\s*:\s*(\"(?:[^\"\\]|\\.)*\")", en_source)
    if match is None:
        return None
    return json.loads(match.group(1))


def _has_en_key(en_source: str, key: str) -> bool:
    return _en_value(en_source, key) is not None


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
# 1) callable 接线与 payload：只有两次确认后的代码路径才以 dry_run:false 调用
# ---------------------------------------------------------------------------


def test_restore_callable_and_payload_contract(source: str, tab_source: str) -> None:
    assert 'const restoreTianyiBackup = callable("restore_tianyi_backup");' in source, (
        "缺少 restore_tianyi_backup callable 接线"
    )
    assert "const restoreTianyiBackup = callable(" in tab_source or "restoreTianyiBackup" in tab_source

    assert len(re.findall(r"\brestoreTianyiBackup\s*\(", source)) == 1, (
        "restore_tianyi_backup 只允许在确认后的执行函数里调用一次（不得自动/重复调用）"
    )
    restore_fn = _callback_source(tab_source, "runRestoreBackup")
    assert "restoreTianyiBackup({" in restore_fn, "runRestoreBackup 必须调用 restoreTianyiBackup"
    assert ', 120000, "恢复备份超时")' in restore_fn, "恢复调用必须 withTimeout 120000ms「恢复备份超时」"

    payload = re.search(r"restoreTianyiBackup\(\{(.*?)\}\), 120000", restore_fn, re.S)
    assert payload, "找不到 restoreTianyiBackup 的 payload 字面量"
    body = payload.group(1)
    assert "zip_path: pathText" in body, "payload.zip_path 必须是当前备份包路径"
    assert 'target_state_dir: String((plan && plan.target_state_dir) || "")' in body, (
        "payload.target_state_dir 必须是 plan.target_state_dir || ''"
    )
    assert "plan: plan" in body, "payload.plan 必须原样传回只读恢复计划"
    assert "dry_run: false" in body, "只有两次确认后才以 dry_run:false 调用"
    assert "dry_run: true" not in body, "前端不得以 dry_run:true 冒充执行"
    assert "overwrite:" not in body, "执行 payload 不直接带 overwrite；执行恢复以 plan 内 overwrite 为准"
    assert "backupOverwrite" not in restore_fn, "runRestoreBackup 不得直接读取覆盖开关，必须使用 plan.overwrite"

    # 后端返回未执行（dry_run / executed:false）时不得假装成功。
    assert "data.dry_run === true || data.executed === false" in restore_fn
    assert "后端未执行恢复（可能仍为 dry-run），未写入任何文件" in restore_fn
    assert "restoreLockRef.current = true" in restore_fn and "restoreLockRef.current = false" in restore_fn

    # 成功：toast + 清空过期 plan；失败分支不得清空 plan（保留重试）。
    assert 'toaster.toast({ title: "FreedeckCY", body: "备份已恢复" })' in restore_fn
    success_part, _, rest = restore_fn.partition("catch (err) {")
    assert "setBackupPlan(null)" in success_part, "恢复成功后应清空过期恢复计划"
    catch_part = rest.partition("finally")[0]
    assert "setBackupPlan(null)" not in catch_part, "恢复失败必须保留 plan 供重试"
    assert "setBackupRestoreError(errorText(err))" in catch_part, "失败应原样记录后端错误文本"


def test_no_automatic_restore_path(tab_source: str) -> None:
    """挂载 / 生成计划 / 渲染都不会调用 runRestoreBackup 或 restoreTianyiBackup。"""
    assert len(re.findall(r"\brunRestoreBackup\s*\(plan, pathText\)", tab_source)) == 1, (
        "runRestoreBackup 只能由第二次确认的 onOK 调用一次"
    )
    effects = re.findall(r"SP_REACT\.useEffect\(\(\) => \{.*?\n    \}, \[[^\]]*\]\);", tab_source, re.S)
    assert effects, "TianyiToolsTab 的 useEffect 应仍存在（回归检查用）"
    for block in effects:
        assert "restoreTianyiBackup" not in block and "runRestoreBackup" not in block, (
            "不允许在 useEffect 中自动恢复"
        )
    # 第一次确认的 onOK 只负责打开第二次确认；第二次确认的 onOK 才调用执行函数。
    on_restore = _callback_source(tab_source, "onRestoreClick")
    first_confirm, _, second_confirm = on_restore.partition("onOK: () => {")
    assert "runRestoreBackup" not in first_confirm, "点击执行按钮本身不得调用恢复函数"
    assert "showFdcModal" in on_restore
    assert on_restore.count("FdcConfirmModal") >= 2, "必须使用两步 FdcConfirmModal"
    assert "void runRestoreBackup(plan, pathText);" in second_confirm, "仅第二次确认的 onOK 调用 runRestoreBackup"
    # 两次 onOK：第一次只打开第二个 modal；第二次（最后一个 onOK）才调用执行函数。
    assert on_restore.count("onOK: () => {") == 2, "应有两次确认的 onOK"
    assert on_restore.count("showFdcModal(") == 2, "两次确认各打开一个 FdcConfirmModal"
    last_ok = on_restore.rfind("onOK: () => {")
    call_pos = on_restore.find("void runRestoreBackup(plan, pathText);")
    assert 0 <= last_ok < call_pos, "runRestoreBackup 必须在第二次确认的 onOK 内"
    first_ok_body = on_restore[: last_ok]
    assert "runRestoreBackup" not in first_ok_body, "第一次确认（及其之前的代码）不得调用执行函数"


# ---------------------------------------------------------------------------
# 2) 计划准入：安全才可执行；不安全/无 plan 禁用并说明
# ---------------------------------------------------------------------------


def test_restore_button_gating_and_busy_contract(source: str, tab_source: str) -> None:
    blocked_fn = _fn_source(source, "backupRestorePlanBlockedReason", "\nfunction backupRestoreFirstNumber(")
    for needle in (
        "plan.supported === false",
        "plan.rejected_files",
        '"reject"',
    ):
        assert needle in blocked_fn, f"backupRestorePlanBlockedReason 应检查 {needle}"
    assert "/不安全|" in blocked_fn or "不安全" in blocked_fn, "应识别危险警告文本（不安全/拒绝等）"

    assert "const backupRestoreBlockedReason = backupRestorePlanBlockedReason(backupPlan)" in tab_source
    assert "backupRestoreBlockedReason === \"unsafe\"" in tab_source
    assert "恢复计划包含不安全项或拒绝项，无法执行；请检查备份包后重新生成计划。" in tab_source
    assert "请先生成恢复计划；确认计划后才能执行恢复。" in tab_source
    assert "请先填写备份包路径，或先导出一次备份" in tab_source

    execute_button = re.search(r'className: "fdc-backup-execute"[^\n]*', tab_source)
    assert execute_button, "缺少「执行恢复…」按钮"
    line = execute_button.group(0)
    assert "disabled: exportBusy || Boolean(backupBusy) || Boolean(backupRestoreBlockedReason)" in line, (
        "执行按钮需在导出/恢复 busy 或计划被禁用时禁用"
    )
    assert 'backupBusy === "restore" ? "恢复中..." : "执行恢复…"' in line, "busy 文案应为「恢复中...」/「执行恢复…」"
    assert "onClick: onRestoreClick" in line

    for class_name in ("fdc-backup-export", "fdc-backup-inspect", "fdc-backup-plan"):
        match = re.search(rf'className: "{class_name}"[^\n]*', tab_source)
        assert match, f"缺少 {class_name} 按钮"
        assert "disabled: exportBusy || Boolean(backupBusy)" in match.group(0), (
            f"{class_name} 在恢复期间必须禁用"
        )
    path_field = re.search(r'className: "fdc-backup-path"[^\n]*', tab_source)
    assert path_field and "disabled: exportBusy || Boolean(backupBusy)" in path_field.group(0), (
        "恢复期间应禁用备份包路径输入"
    )

    assert 'setBackupBusy("restore")' in tab_source
    assert "backupBusy === \"restore\" ? (SP_JSX.jsx(DFL.PanelSectionRow" in tab_source
    assert "正在恢复备份，请勿关闭插件或退出页面…" in tab_source

    # 恢复中通过手写状态守卫拒绝导出/检查/计划/再次恢复。
    for fn_name in ("runExportBackup", "runInspectBackup", "runBackupRestorePlan", "runRestoreBackup"):
        fn = _callback_source(tab_source, fn_name)
        assert "backupBusy" in fn, f"{fn_name} 需要检查 backupBusy"

    # 成功清空 plan 后应回到「无 plan 禁用并说明」。
    assert "const backupRestoreBlockedReason = backupRestorePlanBlockedReason(backupPlan) || (backupRestorePath ? \"\" : \"no_path\")" in tab_source


# ---------------------------------------------------------------------------
# 3) 两次确认文案与取消语义（静态）
# ---------------------------------------------------------------------------


def test_two_step_confirm_content_contract(source: str, tab_source: str) -> None:
    on_restore = _callback_source(tab_source, "onRestoreClick")
    assert 'strTitle: translateString("确认执行备份恢复？")' in on_restore
    assert 'strTitle: translateString("确认恢复到当前插件状态？")' in on_restore
    assert 'strOKButtonText: getLanguage() === "en" ? "Continue" : "继续"' in on_restore
    assert 'strOKButtonText: translateString("执行恢复")' in on_restore
    assert on_restore.count('strCancelButtonText: translateString("取消")') == 2
    assert "现有配置可能被覆盖。此操作不可撤销。确定执行恢复吗？" in on_restore
    assert "backupRestoreConfirmDescription(plan, pathText)" in on_restore
    # 取消回调只做空操作（不恢复、不关第二个 modal）。
    assert on_restore.count("onCancel: () => { }") == 2

    desc_fn = _fn_source(source, "backupRestoreConfirmDescription", "\nfunction TianyiToolsTab(")
    for needle in (
        "即将执行备份恢复，请确认以下信息：",
        "备份包路径：",
        "目标状态目录：",
        "将写入文件数：",
        "将覆盖文件数：",
        "将跳过文件数：",
        "总大小：",
        "冲突数：",
        "警告数：",
        "冲突详情：",
        "警告详情：",
        "恢复会修改当前插件状态目录，且不可撤销。",
        "恢复失败时，后端会自动回滚本次已写入的文件。",
        "建议先导出当前状态备份；备份包不会被自动删除。",
    ):
        assert needle in desc_fn, f"第一次确认缺少文案 {needle}"
    assert "raw.bundle_path || raw.display_bundle_path || pathText" in desc_fn, "确认框应展示 plan 备份包路径"
    assert "raw.target_state_dir || raw.display_target_dir" in desc_fn, "确认框应展示 plan 目标状态目录"
    assert "raw.new_files" in desc_fn and "raw.overwrite_files" in desc_fn and "raw.skipped_files" in desc_fn
    assert "raw.conflicts" in desc_fn and "raw.warnings" in desc_fn
    assert "const skippedFiles = Math.max(0, Number(raw.skipped_files || 0));" in desc_fn
    assert "if (raw.overwrite !== true && skippedFiles > 0)" in desc_fn, "off + 跳过>0 时确认框必须给出明确提示"
    assert "不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划" in desc_fn


def test_overwrite_toggle_contract(source: str, tab_source: str) -> None:
    """「覆盖现有文件」开关：默认关、透传 build 计划、切换清空旧 plan/info 并要求重生成。"""
    assert 'const [backupOverwrite, setBackupOverwrite] = SP_REACT.useState(false);' in tab_source, (
        "backupOverwrite 必须默认关闭"
    )
    assert 'const [backupPlanNotice, setBackupPlanNotice] = SP_REACT.useState("");' in tab_source
    toggle = re.search(r'className: "fdc-backup-overwrite"[^\n]*', tab_source)
    assert toggle, "缺少「覆盖现有文件」ToggleField"
    toggle_line = toggle.group(0)
    assert 'label: "覆盖现有文件"' in toggle_line
    assert "checked: backupOverwrite" in toggle_line
    assert "onChange: onToggleBackupOverwrite" in toggle_line
    assert "disabled: exportBusy || Boolean(backupBusy)" in toggle_line, "恢复/导出期间应禁用覆盖开关"
    assert "开启后恢复会覆盖目标目录已有的同名文件；关闭时只新增缺失文件并跳过已有文件。切换后需要重新生成恢复计划。" in tab_source

    toggle_fn = _callback_source(tab_source, "onToggleBackupOverwrite")
    for needle in (
        "if (exportBusy || backupBusy)",
        "setBackupOverwrite(next)",
        "setBackupPlan(null)",
        "setBackupInfo(null)",
        'setBackupPlanNotice("已切换「覆盖现有文件」选项，请重新生成恢复计划。")',
        "setBackupRestoreError(\"\")",
        "setBackupRestoreResult(null)",
    ):
        assert needle in toggle_fn, f"onToggleBackupOverwrite 缺少 {needle}"

    plan_fn = _callback_source(tab_source, "runBackupRestorePlan")
    assert "buildTianyiBackupRestorePlan({ path: pathText, zip_path: pathText, overwrite: backupOverwrite })" in plan_fn, (
        "生成计划必须把当前覆盖开关作为 overwrite 传给后端"
    )
    assert 'setBackupPlanNotice("")' in plan_fn, "重新生成计划应清除切换提示"
    assert "[backupBusy, backupDraft, backupOverwrite, exportBusy]" in plan_fn

    assert "const backupPlanSkipsExisting = Boolean(backupPlan) && backupPlan.overwrite !== true && Number(backupPlan.skipped_files || 0) > 0;" in tab_source
    assert 'className: "fdc-backup-overwrite-warning"' in tab_source
    assert "不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划" in tab_source
    assert "把插件状态导出为可迁移的备份包；可检查备份包、生成恢复计划，并在两次确认后执行恢复；不会自动恢复或写入任何文件。" in tab_source

    desc_fn = _fn_source(source, "backupRestoreConfirmDescription", "\nfunction TianyiToolsTab(")
    assert "raw.overwrite !== true && skippedFiles > 0" in desc_fn, "确认框提示必须按 plan.overwrite 判定"
    assert "raw.overwrite_files" in desc_fn and "raw.skipped_files" in desc_fn
    assert "将覆盖文件数：" in desc_fn and "将跳过文件数：" in desc_fn

    # 执行路径只信 plan，不读开关。
    restore_fn = _callback_source(tab_source, "runRestoreBackup")
    assert "backupOverwrite" not in restore_fn
    assert "plan: plan" in restore_fn


def test_backup_path_edit_invalidates_plan_contract(source: str, tab_source: str, en_source: str) -> None:
    """R1：改「备份包路径」必须清空旧计划 / 检查结果 / 错误并禁用执行，直到按新路径重新生成。"""
    path_field = re.search(r'className: "fdc-backup-path"[^\n]*', tab_source)
    assert path_field, "缺少备份包路径 TextField"
    field_line = path_field.group(0)
    assert "onChange: onBackupPathChange" in field_line, (
        "路径输入 onChange 必须走失效旧计划的回调，不能只 setBackupDraft"
    )
    assert "setBackupDraft(getTextFieldValue(event))" not in field_line

    path_fn = _callback_source(tab_source, "onBackupPathChange")
    for needle in (
        "if (exportBusy || backupBusy)",
        "const next = getTextFieldValue(event);",
        "if (next === backupDraft)",
        "setBackupDraft(next);",
        "const hadPlan = Boolean(backupPlan);",
        "setBackupPlan(null);",
        "setBackupInfo(null);",
        "if (hadPlan)",
        'setBackupPlanNotice("已修改备份包路径，请重新生成恢复计划。")',
        'setBackupRestoreError("");',
        "setBackupRestoreResult(null);",
        'setBackupError("");',
        'setBackupMessage("");',
    ):
        assert needle in path_fn, f"onBackupPathChange 缺少 {needle}"
    assert "[backupBusy, backupDraft, backupPlan, exportBusy]" in path_fn

    # 清空 plan 后执行按钮由 backupRestoreBlockedReason("no_plan") 禁用，不自动重生成。
    assert 'const backupRestoreBlockedReason = backupRestorePlanBlockedReason(backupPlan) || (backupRestorePath ? "" : "no_path");' in tab_source
    assert "修改路径后需重新生成恢复计划。" in tab_source
    assert _has_en_key(en_source, "已修改备份包路径，请重新生成恢复计划。")
    assert _has_en_key(en_source, "导出后可在这里看到实际路径；检查/生成计划也使用该路径。修改路径后需重新生成恢复计划。")


def test_download_queue_effect_is_stable(tab_source: str) -> None:
    """顺手修复：loadDownloadQueue 依赖 queueBusy 导致 effect 解析后无限重拉；改为 ref 防重入 + 稳定依赖。"""
    assert "const queueBusyRef = SP_REACT.useRef(false);" in tab_source
    load_queue = _callback_source(tab_source, "loadDownloadQueue")
    assert "if (queueBusyRef.current)" in load_queue
    assert "queueBusyRef.current = true;" in load_queue
    assert "queueBusyRef.current = false;" in load_queue
    assert "}, [queueBusy]);" not in load_queue, "loadDownloadQueue 不能再依赖 queueBusy，否则 effect 循环"
    assert load_queue.rstrip().endswith("}, []);"), "loadDownloadQueue 应为稳定依赖"
    assert re.search(
        r"SP_REACT\.useEffect\(\(\) => \{\s*void loadDownloadQueue\(\);\s*\}, \[loadDownloadQueue\]\);",
        tab_source,
    ), "下载队列 effect 仍按 loadDownloadQueue 依赖挂载一次"


# ---------------------------------------------------------------------------
# 4) 结果 / 错误 / 重试 / 动态字段
# ---------------------------------------------------------------------------


def test_failure_retry_and_result_render_contract(source: str, tab_source: str) -> None:
    assert '"data-fdc-i18n-skip": "1", children: backupRestoreError' in tab_source, (
        "后端恢复错误必须放在 data-fdc-i18n-skip 节点里，原样显示"
    )
    assert 'children: ["恢复失败：", SP_JSX.jsx("span"' in tab_source, "失败行应以「恢复失败：」+ 原样错误展示"
    assert "恢复计划已保留，可重试；不会自动重试。" in tab_source
    retry = re.search(r'className: "fdc-backup-restore-retry"[^\n]*', tab_source)
    assert retry, "缺少重试恢复按钮"
    assert "onClick: onRestoreClick" in retry.group(0), "重试必须同样走两次确认，不能直接调用 restore"
    assert "children: \"重试恢复\"" in retry.group(0)
    assert "disabled: exportBusy || Boolean(backupBusy) || Boolean(backupRestoreBlockedReason)" in retry.group(0)

    assert 'className: "fdc-backup-restore-result"' in tab_source
    for needle in (
        "备份已恢复",
        "已写入文件：",
        "其中新增：",
        "其中覆盖：",
        "跳过文件：",
        "总大小：",
        "需要重建的文件：",
        "警告：",
        "请重启插件/Decky 或重新加载页面，使恢复的状态生效。",
        "恢复后重新加载状态失败，请手动重启插件/Decky。",
    ):
        assert needle in tab_source, f"成功结果区缺少文案 {needle}"

    summary_fn = _fn_source(source, "backupRestoreSummary", "\nfunction backupRestoreRebuildText(")
    for field in ("restored_files", "written", "created_files", "overwritten", "skipped", "total_bytes", "rebuild_required", "warnings"):
        assert field in summary_fn, f"backupRestoreSummary 应动态读取 {field}"
    assert "raw.actions" in summary_fn, "计数缺失时应能从 actions 动态回退"
    assert "state_reloaded" in summary_fn

    # 结果区里的动态值（消息 / 路径 / 计数）都应有 i18n-skip 保护。
    assert '"data-fdc-i18n-skip": "1", style: { opacity: 0.82, wordBreak: "break-word" }, children: backupRestoreView.message' in tab_source
    assert '"data-fdc-i18n-skip": "1", children: String(backupRestoreView.restored)' in tab_source
    assert "backupRestoreView.rebuild.slice(0, 8).map" in tab_source
    assert "backupRestoreView.warnings.slice(0, 6).map" in tab_source

    # 成功后清空 plan / backupInfo（避免用旧计划再次执行）。
    assert "setBackupRestoreResult(data);" in tab_source
    assert "setBackupPlan(null);" in tab_source
    assert "setBackupInfo(null);" in tab_source
    assert "setBackupRestoreError(\"\")" in tab_source


# ---------------------------------------------------------------------------
# 5) 英文词条：所有新增文案都要有非空英文，不得残留中文
# ---------------------------------------------------------------------------


NEW_I18N_KEYS = (
    "把插件状态导出为可迁移的备份包；可检查备份包、生成恢复计划，并在两次确认后执行恢复；不会自动恢复或写入任何文件。",
    "恢复计划（尚未执行）",
    "恢复计划已生成；确认后可执行恢复",
    "执行恢复…",
    "确认执行备份恢复？",
    "即将执行备份恢复，请确认以下信息：",
    "备份包路径：",
    "目标状态目录：",
    "将写入文件数：",
    "将覆盖文件数：",
    "将跳过文件数：",
    "总大小：",
    "冲突数：",
    "警告数：",
    "冲突详情：",
    "警告详情：",
    "恢复会修改当前插件状态目录，且不可撤销。",
    "恢复失败时，后端会自动回滚本次已写入的文件。",
    "建议先导出当前状态备份；备份包不会被自动删除。",
    "确认恢复到当前插件状态？",
    "现有配置可能被覆盖。此操作不可撤销。确定执行恢复吗？",
    "执行恢复",
    "请先生成恢复计划；确认计划后才能执行恢复。",
    "恢复计划包含不安全项或拒绝项，无法执行；请检查备份包后重新生成计划。",
    "恢复计划已保留，可重试；不会自动重试。",
    "重试恢复",
    "备份已恢复",
    "已写入文件：",
    "其中新增：",
    "其中覆盖：",
    "跳过文件：",
    "需要重建的文件：",
    "警告：",
    "请重启插件/Decky 或重新加载页面，使恢复的状态生效。",
    "恢复后重新加载状态失败，请手动重启插件/Decky。",
    "后端未执行恢复（可能仍为 dry-run），未写入任何文件",
    "恢复备份超时",
    "恢复备份失败",
    "正在恢复备份，请勿关闭插件或退出页面…",
    "覆盖现有文件",
    "开启后恢复会覆盖目标目录已有的同名文件；关闭时只新增缺失文件并跳过已有文件。切换后需要重新生成恢复计划。",
    "已切换「覆盖现有文件」选项，请重新生成恢复计划。",
    "不会覆盖现有文件，如需恢复旧配置请开启覆盖并重新生成计划",
)


def test_new_restore_strings_have_english_entries(en_source: str) -> None:
    missing = [key for key in NEW_I18N_KEYS if not _has_en_key(en_source, key)]
    assert not missing, "以下备份恢复新文案缺少英文词条：\n" + "\n".join(f"  {key!r}" for key in missing)
    bad = []
    for key in NEW_I18N_KEYS:
        value = _en_value(en_source, key) or ""
        if not value.strip() or CJK_RE.search(value):
            bad.append((key, value))
    assert not bad, "以下英文词条为空或残留中文：\n" + "\n".join(f"  {key!r}: {value!r}" for key, value in bad)

    # 已存在的词条：取消 / 恢复失败：在 EN_MISSING / EN_BASE 中；继续沿用既有 EN_BASE 词条。
    missing_source = (REPO_ROOT / "src" / "i18n.missing.ts").read_text(encoding="utf-8")
    all_en = en_source + "\n" + missing_source
    assert _has_en_key(all_en, "取消")
    assert _has_en_key(all_en, "恢复失败：")
    assert _has_en_key(en_source, "继续")


def test_restore_only_in_tools_tab(source: str) -> None:
    """restore callable 只应在 TianyiToolsTab 内被使用，且备份区未调用删除接口。"""
    assert source.count("restoreTianyiBackup") >= 2  # callable 定义 + runRestoreBackup 调用
    assert "deleteTianyiBackup" not in source
    assert "removeTianyiBackup" not in source
    assert "unlink" not in source.lower(), "前端不应自行删除备份包"


# ---------------------------------------------------------------------------
# 6) 行为 harness
# ---------------------------------------------------------------------------


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not HARNESS.is_file(), reason="tests/ui/backup_restore_harness.cjs missing")
def test_backup_restore_behaviour_harness() -> None:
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
            "backup restore UI harness failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert "BACKUP_RESTORE_UI_HARNESS_OK" in result.stdout, result.stdout
    # 要求至少覆盖声明的场景数（防止 harness 被意外清空）。
    assert result.stdout.count("PASS ") >= 8, result.stdout
    assert "two-step confirm" in result.stdout
    assert "restore timeout 120s" in result.stdout
    assert "failure inline" in result.stdout
    assert "overwrite toggle" in result.stdout
