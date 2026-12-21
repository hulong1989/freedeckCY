"""Steam 工坊本地错误 / 状态文案英文化（v0.58.31, R3）。

审计遗留：工坊的 statusError / listError / detailError / keyError / statusMessage 及
listing.message 的本地兜底整段包在 ``data-fdc-i18n-skip`` 里，英文模式仍显示中文兜底。

修复原则：
- **只翻前端自己的固定文案**：超时 / fallback / AppID 校验 / 保存清除状态，走
  ``steamWorkshopUiText()`` 白名单（命中才 ``fdcUiText``，否则原样）。
- **后端动态中文错误不硬翻**：``status.error``、``detail.warnings`` 以及
  ``listing.message`` 非空时保持原样（仍保留 ``data-fdc-i18n-skip``，DOM 扫描也不碰）。
- 中文模式由 ``fdcUiText`` 的语言门控保持原文（i18n harness 另行验证）。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
INDEX_TSX = REPO_ROOT / "src" / "index.tsx"
I18N_EN = REPO_ROOT / "src" / "i18n.en.ts"
I18N_MISSING = REPO_ROOT / "src" / "i18n.missing.ts"

LOCAL_TEXTS = (
    "Steam AppID 必须是数字",
    "读取 Steam 工坊配置超时",
    "读取 Steam 工坊配置失败",
    "读取 Steam 工坊列表超时",
    "读取 Steam 工坊列表失败",
    "读取 Steam 工坊详情超时",
    "读取 Steam 工坊详情失败",
    "保存 Steam Web API Key 超时",
    "保存 Steam Web API Key 失败",
    "清除 Steam Web API Key 超时",
    "清除 Steam Web API Key 失败",
    "Steam Web API Key 已保存",
    "已清除 Steam Web API Key",
    "尚未配置 Steam Web API Key，可先打开工坊网页浏览",
    "未获取到 Steam AppID，可用工坊网页搜索，或手动输入 AppID",
)


@pytest.fixture(scope="session")
def source() -> str:
    assert INDEX_TSX.is_file(), f"缺少前端源码 {INDEX_TSX}"
    return INDEX_TSX.read_text(encoding="utf-8")


def _slice_top_level(source: str, start_marker: str) -> str:
    start = source.find(start_marker)
    assert start != -1, f"src/index.tsx 中找不到 {start_marker!r}"
    rest = source[start + 1 :]
    next_decl = re.search(r"^(?:function |class |var |const |export )", rest, re.MULTILINE)
    end = len(source) if next_decl is None else start + 1 + next_decl.start()
    return source[start:end]


def test_workshop_local_ui_text_is_whitelist_only(source: str) -> None:
    """本地文案白名单只含前端固定文案；命中才 fdcUiText，后端动态错误原样返回。"""
    start = source.index("const STEAM_WORKSHOP_LOCAL_UI_TEXT = new Set([")
    end = source.index("]);", start)
    whitelist = source[start:end]
    for text in LOCAL_TEXTS:
        assert f'"{text}"' in whitelist, f"本地工坊文案白名单缺少 {text!r}"
    # 后端动态文案（Key 无效原因 / 校验失败详情）不在白名单，不得整句硬翻。
    for backend_text in (
        "Steam Web API Key 无效",
        "校验 Steam Web API Key 失败",
        "Steam AppID 不合法",
    ):
        assert f'"{backend_text}"' not in whitelist, f"后端动态错误不应进入本地白名单: {backend_text!r}"
    helper = _slice_top_level(source, "function steamWorkshopUiText(")
    assert "STEAM_WORKSHOP_LOCAL_UI_TEXT.has(text) ? fdcUiText(text) : text" in helper, (
        "steamWorkshopUiText 必须只翻译白名单命中的本地文案，未命中返回原文"
    )


def test_workshop_error_states_and_status_use_localized_helper(source: str) -> None:
    """statusError/listError/detailError/keyError/statusMessage 不再把中文兜底裸放进 skip。"""
    body = _slice_top_level(source, "function SteamWorkshopModal(")
    expected = (
        "children: steamWorkshopUiText(keyError)",
        "children: steamWorkshopUiText(detailError)",
        "children: steamWorkshopUiText(statusError)",
        "children: steamWorkshopUiText(listError)",
        "children: steamWorkshopUiText(statusMessage)",
        'steamWorkshopUiText(listing.message || "未获取到 Steam AppID，可用工坊网页搜索，或手动输入 AppID")',
        'steamWorkshopUiText(listing.message || "尚未配置 Steam Web API Key，可先打开工坊网页浏览")',
    )
    for needle in expected:
        assert needle in body, f"工坊文案未走本地英文化 helper: {needle}"
    # 本地文案的渲染节点仍带 skip：避免英文模式被 DOM 扫描再翻一次（尤其已是英文时）。
    for raw in ("statusError", "listError", "detailError", "keyError", "statusMessage"):
        assert f'"data-fdc-i18n-skip": "1", children: steamWorkshopUiText({raw})' in body, (
            f"{raw} 的渲染节点应保留 data-fdc-i18n-skip 并只由 helper 翻译"
        )


def test_backend_workshop_errors_and_data_stay_raw(source: str) -> None:
    """后端数据/动态错误仍原样展示：不进白名单，也不经 steamWorkshopUiText。"""
    body = _slice_top_level(source, "function SteamWorkshopModal(")
    assert '"data-fdc-i18n-skip": "1", children: status.error' in body, (
        "status.error 是后端动态文案，必须保持原样（data-fdc-i18n-skip）"
    )
    assert "steamWorkshopUiText(status.error)" not in body, "不得硬翻 status.error"
    for backend_expr in ("status.error", "detail.description", "detail.warnings", "entry.title"):
        assert f"steamWorkshopUiText({backend_expr})" not in body, f"后端数据不应经过工坊翻译 helper: {backend_expr}"


def test_workshop_local_texts_have_english_dictionary_entries() -> None:
    """白名单里的每条本地文案都要有英文词典词条（EN_BASE 或 EN_MISSING 之一）。"""
    dictionaries = I18N_EN.read_text(encoding="utf-8") + I18N_MISSING.read_text(encoding="utf-8")
    for text in LOCAL_TEXTS:
        assert f'"{text}":' in dictionaries, f"工坊本地文案缺少英文词条: {text!r}"


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([str(Path(__file__))]))
