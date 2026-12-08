"""QAM「已安装游戏可更新」提示（installed_updates toast）前端源码契约测试。

背景与回归目标
--------------
后端 ``check_installed_updates`` 把检查结果写进面板状态
``state.installed_updates = {count, checked, updated_at, message}``；
``src/index.tsx`` 的 QAM 面板（``Content`` 组件，承载库页/已安装页）必须用一个
独立的 ``useEffect`` 消费该状态：

* ``count > 0`` 时用 ``installedUpdatesNoticeRef`` 按
  ``${notice.updated_at || 0}:${count}`` 去重，避免面板轮询反复弹 toast；
* toast 文案固定为中文 ``发现 ${count} 个游戏可更新，可在「已安装」页更新``，
  两段中文由 ``src/i18n.en.ts`` 词典 key ``"发现 "`` /
  ``" 个游戏可更新，可在「已安装」页更新"`` 覆盖翻译。

历史回归：该 effect 曾被误放进 ``LibraryTimeBlock``（库页时间块组件，Hook 作用域
错误，引用不到面板 state/ref），随后由
``9a57058 fix: scope update notice effect to library page`` 挪回面板组件里
``catalog_update_notice`` 提示 effect 之后。因此这里还要守住位置：effect 必须
出现在 ``catalog_update_notice`` effect 之后、并且与它处于同一个组件（库页/QAM
面板区域），而不是设置页或 LibraryTimeBlock。

本文件只做 ``src/index.tsx`` / ``src/i18n.en.ts`` 的文本级契约断言，不启动
Node / 浏览器 / Decky 运行时，可离线运行。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
I18N_EN = REPO_ROOT / "src" / "i18n.en.ts"

# 与 src/index.tsx 保持同一份字面量：面板状态字段、去重 ref、toast 文案片段。
CATALOG_NOTICE_STATE = "state.catalog_update_notice"
INSTALLED_UPDATES_STATE = "state.installed_updates"
NOTICE_REF = "installedUpdatesNoticeRef"
TOAST_BODY_PREFIX = "发现"
TOAST_BODY_SUFFIX = " 个游戏可更新，可在「已安装」页更新"

# 编译产物（恢复出的 TSX）里 useEffect 的统一写法。
_EFFECT_OPEN = "SP_REACT.useEffect(() => {"


# ---------------------------------------------------------------------------
# 读源码 / 解析 useEffect 块（纯文本，不跑 UI）
# ---------------------------------------------------------------------------


def _read_text(path: Path) -> str:
    assert path.is_file(), f"缺少前端源码 {path}"
    return path.read_text(encoding="utf-8")


@pytest.fixture(scope="session")
def index_source() -> str:
    """``src/index.tsx`` 源码文本（session 级缓存，只读）。"""
    return _read_text(INDEX_TSX)


@pytest.fixture(scope="session")
def i18n_en_source() -> str:
    """``src/i18n.en.ts`` 英文词典源码文本（session 级缓存，只读）。"""
    return _read_text(I18N_EN)


def _effect_blocks(source: str, deps: str) -> list[tuple[int, int, str]]:
    """按结束标记 ``}, [deps]);`` 反查 useEffect 块。

    返回 ``(start, end, text)`` 三元组列表；``start`` 指向
    ``SP_REACT.useEffect(() => {``，``end`` 指向依赖数组结束的 ``);`` 之后。
    这些 effect 体内没有嵌套的 ``SP_REACT.useEffect``，所以从结束标记往前
    ``rfind`` 起点是可靠的。
    """
    end_re = re.compile(r"\},\s*\[" + re.escape(deps) + r"\]\)\s*;")
    blocks: list[tuple[int, int, str]] = []
    for end in end_re.finditer(source):
        start = source.rfind(_EFFECT_OPEN, 0, end.start())
        assert start != -1, f"依赖 [{deps}] 的 SP_REACT.useEffect 缺少起点"
        blocks.append((start, end.end(), source[start : end.end()]))
    return blocks


def _installed_notice_effects(source: str) -> list[tuple[int, int, str]]:
    """返回消费 ``state.installed_updates`` 且使用去重 ref 的提示 effect 块。"""
    blocks = _effect_blocks(source, INSTALLED_UPDATES_STATE)
    assert blocks, (
        "src/index.tsx 缺少依赖 [state.installed_updates] 的 SP_REACT.useEffect："
        "已安装游戏可更新提示 effect 丢失"
    )
    matched = [block for block in blocks if NOTICE_REF in block[2]]
    assert matched, (
        f"依赖 [state.installed_updates] 的 effect 未使用 {NOTICE_REF} 去重"
    )
    return matched


def _enclosing_component(source: str, position: int) -> str:
    """返回 ``position`` 之前最近的一个顶层 ``function Name(`` 组件名。"""
    components = re.finditer(r"^function\s+(\w+)\s*\(", source, re.MULTILINE)
    enclosing = ""
    for match in components:
        if match.start() > position:
            break
        enclosing = match.group(1)
    assert enclosing, "src/index.tsx 中找不到包含该位置的顶层组件函数"
    return enclosing


# ---------------------------------------------------------------------------
# 1) effect 存在并消费面板状态
# ---------------------------------------------------------------------------


def test_installed_updates_notice_effect_reads_panel_state(index_source: str) -> None:
    """effect 读取 ``state.installed_updates``，仅在 ``count > 0`` 时调用 toaster。"""
    effect = _installed_notice_effects(index_source)[0][2]

    assert re.search(
        r"const\s+notice\s*=\s*state\.installed_updates\s*\|\|\s*\{\s*\}",
        effect,
    ), "installed_updates 提示 effect 未读取 state.installed_updates"
    assert re.search(
        r"const\s+count\s*=\s*Number\(notice\.count\s*\|\|\s*0\)",
        effect,
    ), "installed_updates 提示 effect 未从 notice.count 取可更新数量"
    assert re.search(
        r"if\s*\(\s*count\s*<=\s*0\s*\)\s*return;",
        effect,
    ), "count <= 0 时不应弹「可更新」提示"
    assert re.search(r"toaster\.toast\(\s*\{", effect), (
        "installed_updates 提示 effect 未调用 toaster.toast"
    )
    assert re.search(r"title:\s*[\"']freedeckCY[\"']", effect), (
        "installed_updates toast 标题应为 freedeckCY"
    )


# ---------------------------------------------------------------------------
# 2) ref + 时间戳 key 去重
# ---------------------------------------------------------------------------


def test_installed_updates_notice_effect_dedupes_by_ref_and_key(index_source: str) -> None:
    """用 ``installedUpdatesNoticeRef`` 与 ``${updated_at}:${count}`` key 去重。"""
    effect = _installed_notice_effects(index_source)[0][2]

    assert re.search(
        r"const\s+installedUpdatesNoticeRef\s*=\s*SP_REACT\.useRef\(\s*[\"']\s*[\"']\s*\)",
        index_source,
    ), "src/index.tsx 缺少 installedUpdatesNoticeRef = useRef(\"\") 声明"
    assert re.search(
        r"const\s+key\s*=\s*`\$\{notice\.updated_at(?:\s*\|\|\s*0)?\}:\$\{count\}`\s*;",
        effect,
    ), "installed_updates 提示缺少 `${notice.updated_at}:${count}` 去重 key"
    assert re.search(
        r"if\s*\(\s*installedUpdatesNoticeRef\.current\s*===\s*key\s*\)\s*return;",
        effect,
    ), "installed_updates 提示缺少 ref 去重判断"
    assert re.search(
        r"installedUpdatesNoticeRef\.current\s*=\s*key\s*;",
        effect,
    ), "installed_updates 提示缺少 ref 记录（同一 key 不再重复弹）"

    key_at = effect.index("const key =")
    compare_at = effect.index("installedUpdatesNoticeRef.current === key")
    record_at = effect.index("installedUpdatesNoticeRef.current = key;")
    toast_at = effect.index("toaster.toast(")
    assert key_at < compare_at < record_at < toast_at, (
        "去重顺序应为：先算 key -> 比对 ref -> 记录 ref -> 再弹 toast"
    )


# ---------------------------------------------------------------------------
# 3) toast 中文文案
# ---------------------------------------------------------------------------


def test_installed_updates_notice_toast_body_is_chinese_hint(index_source: str) -> None:
    """toast 文案为「发现 N 个游戏可更新，可在「已安装」页更新」并使用 count 插值。"""
    effect = _installed_notice_effects(index_source)[0][2]

    assert re.search(
        r"body:\s*`\s*发现\s+\$\{count\}\s*个游戏可更新，可在「已安装」页更新\s*`",
        effect,
    ), "installed_updates toast 文案缺失，或不再使用 ${count} 插值"
    assert TOAST_BODY_PREFIX in effect, "installed_updates toast 文案缺少「发现」"
    assert "已安装" in effect, "installed_updates toast 文案缺少「已安装」页引导"
    assert TOAST_BODY_SUFFIX in effect, (
        "installed_updates toast 文案缺少「个游戏可更新，可在「已安装」页更新」"
    )


# ---------------------------------------------------------------------------
# 4) 位置契约：紧跟 catalog_update_notice effect、同一组件（库页/QAM 面板区）
# ---------------------------------------------------------------------------


def test_installed_updates_notice_effect_follows_catalog_update_notice(
    index_source: str,
) -> None:
    """effect 在 ``catalog_update_notice`` effect 之后、同组件内，且不在设置页。"""
    catalog_blocks = [
        block
        for block in _effect_blocks(index_source, CATALOG_NOTICE_STATE)
        if "catalogNoticeRef" in block[2]
    ]
    assert catalog_blocks, "src/index.tsx 缺少 catalog_update_notice 提示 effect 标记"
    catalog_start, catalog_end, _ = catalog_blocks[0]

    installed_effects = _installed_notice_effects(index_source)
    placed = [block for block in installed_effects if block[0] > catalog_end]
    assert placed, (
        "installed_updates 提示 effect 未出现在 catalog_update_notice effect 之后："
        "疑似被挪到设置页 / LibraryTimeBlock 等错误作用域"
    )

    installed_start = placed[0][0]
    installed_component = _enclosing_component(index_source, installed_start)
    catalog_component = _enclosing_component(index_source, catalog_start)
    assert installed_component == catalog_component, (
        f"installed_updates 提示 effect 位于 {installed_component}，"
        f"而 catalog_update_notice effect 位于 {catalog_component}：两者应同属"
        "承载库页的 QAM 面板组件"
    )
    assert installed_component != "SettingsPage", (
        "installed_updates 提示 effect 不应放在设置页"
    )
    assert installed_component != "LibraryTimeBlock", (
        "installed_updates 提示 effect 不应放在 LibraryTimeBlock"
        "（历史回归位置：Hook 作用域错误，引用不到面板 state/ref）"
    )


# ---------------------------------------------------------------------------
# 5) 英文词典收录 toast 文案的两段 key
# ---------------------------------------------------------------------------


def test_i18n_en_contains_installed_update_notice_strings(i18n_en_source: str) -> None:
    """``src/i18n.en.ts`` 必须收录 toast 文案的两段词典 key。"""
    for entry in ('"发现 "', '" 个游戏可更新，可在「已安装」页更新"'):
        assert entry in i18n_en_source, (
            f"src/i18n.en.ts 缺少 installed_updates toast 词典条目 {entry}"
        )

    # 词条必须是非空普通字符串字面量（i18n 覆盖由 test_i18n_coverage.py 兜底）。
    for key in ("发现 ", " 个游戏可更新，可在「已安装」页更新"):
        match = re.search(
            r'^\s*"' + re.escape(key) + r'"\s*:\s*"([^"]*)"',
            i18n_en_source,
            re.MULTILINE,
        )
        assert match is not None, f"src/i18n.en.ts 的 {key!r} 词条不是普通字符串字面量"
        assert match.group(1).strip(), f"src/i18n.en.ts 的 {key!r} 英文翻译为空"
