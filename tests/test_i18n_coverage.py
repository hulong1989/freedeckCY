"""src/i18n* 前端词典与语言选择接线的离线契约测试。

测试目标（全部离线，不启动 Node / 浏览器 / Decky 运行时）：

1. **可解析性**：用纯 Python 的轻量 JS/TS 扫描器解析
   ``src/i18n.en.ts`` / ``src/i18n.missing.ts`` 里的字符串字典。
   ``src/index.tsx`` 是恢复出来的编译产物（压缩后的 JS/TSX），
   扫描器必须正确处理字符串转义、模板字符串、``${...}`` 嵌套、注释、
   正则字面量，否则会漏掉或误报中文文案。
2. **词典契约**：英文值必须是非空字符串、不能残留中文、不能是
   "中文 key 原样映射到中文 value"；同一字典内不允许新增重复 key；
   不允许新增畸形条目（代码片段被当成 key/value）。
   词表格式要求：``const EN_BASE: Record<string, string> = { "中文": "English", ... }``
   形式，只使用普通字符串字面量（不支持模板字面量/展开/计算属性）；
   ``EN`` 必须按 ``{ ...EN_BASE, ...EN_MISSING }`` 顺序合并。
3. **引用覆盖率**：``src/index.tsx`` 里被引用到的中文文案
   （``translateString("...")`` 的显式字面量参数、普通字符串字面量、
   模板字符串）应当能在词典中命中，或者在 ``translateString()``
   的动态兜底（计数/时间正则 + 短语替换）下被翻译干净。
4. **语言选择接线**：``i18n.ts`` 暴露 getLanguage/hasLanguage/setLanguage/
   useLanguage/translateString/applyLanguage/startI18nObserver/useI18nRoot，
   ``index.tsx`` 里必须有 LanguageChooser、LanguageSection、useLanguage()
   调用、``data-fdc-i18n`` 根节点与 ``useI18nRoot()`` 挂钩。

关于"既有缺口"：仓库里存在历史遗留缺口（EN_MISSING 942 条词条、19 条 v0.28.0
时期从压缩源码误提取的畸形条目、7 个重复 key、10 个跨词典覆盖 key、30 条
translateString() 兜底后仍残留中文的界面字面量）。这些缺口已在下方的
``KNOWN_*`` 基线中登记，**测试只对"新增缺口"失败**，不会因为存量缺口而红；
真正的清理（删除畸形条目、补齐翻译）会让基线子集继续成立，无需改测试。
只有确实新增未翻译文案、或新增畸形/重复词条时才需要更新词典，而不是更新本文件。
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import warnings
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = REPO_ROOT / "src"
I18N_TS = SRC_DIR / "i18n.ts"
I18N_EN = SRC_DIR / "i18n.en.ts"
I18N_MISSING = SRC_DIR / "i18n.missing.ts"
INDEX_TSX = SRC_DIR / "index.tsx"

# 与 src/i18n.ts 中 CJK 正则保持同一区间：中文（含 CJS 统一表意文字、
# 中文标点、全角字符）。用于判断"文案是否需要翻译"。
CJK_RE = re.compile(r"[\u3400-\u9fff\u3000-\u303f\uff00-\uffef]")
# 与 src/i18n.ts 的 FULLWIDTH 正则保持一致：仅全角标点/全角字符区间，不含汉字。
FULLWIDTH_RE = re.compile(r"[\u3000-\u303f\uff00-\uffef]")


def warnings_message(message: str) -> None:
    """用 UserWarning 汇报存量缺口（出现在 pytest 的 warnings summary，不影响通过）。"""
    warnings.warn(message, stacklevel=2)


# ---------------------------------------------------------------------------
# 既有缺口基线（v0.51.0 / HEAD 7623c6a 实测值）。
#
# 这些集合只用于"放行存量问题"：断言一律写成
#     current - KNOWN == 空
# 因此基线内容被清掉（问题被修复）时测试仍然通过；
# 但如果出现基线之外的新问题，测试会失败并给出具体条目。
# ---------------------------------------------------------------------------

# EN_MISSING 中历史遗留的重复 key（JS 对象字面量会静默去重，后者生效）。
KNOWN_DUPLICATE_KEYS = frozenset(
    {
        "百度",
        "网盘",
        "退出",
        "下载源",
        "已选择",
        "大小未知",
        "选择此源",
    }
)

# EN = { ...EN_BASE, ...EN_MISSING } 中，EN_MISSING 覆盖 EN_BASE 的历史 key。
KNOWN_CROSS_DICT_OVERLAP = frozenset(
    {
        "全部游戏",
        "刷新中...",
        "加载中...",
        "安装",
        "已安装",
        "扫描中...",
        "扫描完成",
        "操作失败",
        "更新包已下载",
        "检查中...",
    }
)

# v0.28.0 从压缩源码自动提取时误收进 EN_BASE / EN_MISSING 的畸形条目：
# key 是跨模板字符串截断的代码片段（含反引号 / 未闭合 ${...} / 分号 / 注释），
# 运行时永远不可能命中，属于"畸形词典"。按 (key, value) 的 SHA-256 登记，
# 这样删除它们（修复）后基线依然成立，无需改测试。
KNOWN_MALFORMED_ENTRY_FINGERPRINTS = frozenset(
    {
        # EN_BASE：15 条（i18n.en.ts 第 271-285 行）
        "b6ec08e3c30e5c04d09a2aa9a30b4232a9a5eaf1ef5f0c2efb4ec91447c38ff9",
        "8aee88bfb738e1af2c014b4b161fc9c8a12469bfdce17c5eddc4af7fad7935ce",
        "b863907a939da0377b795762d1a5e197bfb82a9d1111eeba76d125219e43faed",
        "21400d04e8c109f2961b71adeea1964d39e02bf914f8b7f401575e8350a80af3",
        "e535a1e7dd6b3e6d4f327f79686dd383757e991867fa04acd8a8d26ec160c799",
        "2ff6e78301bd53288195d56b6569e813ea7d2e0e616e5bb8007e352e85ac4cda",
        "219ab75ac732b31ff6cf4cd8343dd4b4485092ce9e0cbd3d36cd0a18bec3f405",
        "135560b1f889efd7e44b000dba210d6eac027d66c536f933bc864ffffc8eb43e",
        "46d6f2607bcd1dddb5eff31dae6269319e00b205b6157549c2970f4b9271018a",
        "11cc65c30a900cd475a9a3356959ab30b74063f129cb8d07de1c1358288d32c7",
        "7858bed9a633320a8a9cef8d763849cf883549173c19ee00c95bb264336087c0",
        "d06e7a12ce79645e8ddc4eb82e22d8af49fc890ae4044b5bdfd8181219a27f54",
        "4c0c7e30b6cd56160f678152d54ae3e3eae5ab54b1edff890d69c3ef6a7f259e",
        "c69ae1add3e8fb4a2b7b8aa5872b8747bfbd37e676704a0ea56aa0881943d169",
        "0f58a0a4498744a0ac6be664d01409dbf635a2430f60bfe728708adbc13ddd11",
        # EN_MISSING：4 条（i18n.missing.ts 第 155/156/163/182 行，${...} 未闭合）
        "311bc0efbc0f1215c77c68f444ab375bc5f281ba70f034ab681e48b94cb05f2e",
        "192986ea99d2e00d19e8010d04449fbdc2066733c3f2b466ac52022dad3a2ac5",
        "d4c28e22adde8461bc446f3856d96136f65ed0d13bf3747e5e078237cf2636e3",
        "b32a4fc17b2f62e06ff352bd1a2a330508910f363dc8ea378840e7f802c028c6",
    }
)

# src/index.tsx 中普通中文字符串字面量里，translateString() 兜底后仍残留中文的存量集合
# （精确 key 缺失且动态正则/短语兜底覆盖不到）。v0.51.0 实测 30 条，均为历史文案，
# 补齐词典后该集合只会收缩。
KNOWN_UNTRANSLATED_LITERALS = frozenset(
    {
        " · 已筛选",
        "Steam 快捷方式",
        "、",
        "例如 /home/deck/Downloads/catalog.csv；先校验、备份旧清单再原子替换",
        "回滚中...",
        "回滚到上一份目录",
        "回滚目录失败",
        "回滚目录超时",
        "失败的任务",
        "安装完成后自动重启 Steam",
        "导入本地目录失败",
        "导入本地目录超时",
        "将删除扫描结果中标记为可安全清理的文件（更新包、隔离的坏文件/半成品）；历史云存档备份不会删除。确定继续？",
        "已移除任务记录",
        "我",
        "手动导入本地目录 CSV 路径",
        "扫描插件更新包、失败/不支持续传时隔离的坏文件、历史云存档备份；只删除可安全重新获取的文件，历史备份默认保留。",
        "校验并导入本地目录",
        "检查下载/安装目录是否可写、磁盘剩余空间是否充足；开始安装时也会自动检查，异常时仍可选择继续。",
        "检查自有服务器/GitHub；可直接交给 Decky 安装（需在 Decky 弹窗确认），也可只下载更新包手动安装。",
        "正在回滚上一份目录...",
        "正在校验并导入本地目录...",
        "清理项",
        "目录已回滚到上一份备份",
        "读取任务中心...",
        "进行中的任务",
        "重新下载失败",
        "重新下载超时",
        "默认关闭；仅在写入 Steam 快捷方式后触发，可能中断正在运行的游戏",
        "，旧清单已备份",
    }
)

# 作为 translateString("...") 显式字面量参数出现、但词典里没有精确 key 的存量集合。
# 显式调用点大多在 Decky ConfirmModal / toast，不在 DOM 扫描范围内，因此
# "显式参数必须能被精确/动态兜底翻译"是强契约：v0.51.0 实测缺口为 0，直接硬断言。
KNOWN_UNTRANSLATED_EXPLICIT_ARGUMENTS: frozenset[str] = frozenset()


# ---------------------------------------------------------------------------
# 轻量 JS/TS 扫描器：解析字符串字典 + 提取 index.tsx 字面量
# ---------------------------------------------------------------------------


class FrontendSourceError(AssertionError):
    """前端源码无法按预期解析（说明词表格式被破坏，或测试基建需要升级）。"""


_STRING_QUOTES = ("\"", "'")


class _Scanner:
    """带行号跟踪的最小 JS 词法扫描器（字符串/注释/模板/正则）。"""

    __slots__ = ("source", "pos", "line")

    def __init__(self, source: str, pos: int = 0, line: int = 1) -> None:
        self.source = source
        self.pos = pos
        self.line = line

    def at_end(self) -> bool:
        return self.pos >= len(self.source)

    def peek(self) -> str:
        return self.source[self.pos] if self.pos < len(self.source) else ""

    def advance(self, count: int = 1) -> str:
        chunk = self.source[self.pos : self.pos + count]
        self.pos += len(chunk)
        self.line += chunk.count("\n")
        return chunk

    def skip_ignorable(self) -> None:
        """跳过空白与 //、/* */ 注释。"""
        source = self.source
        while self.pos < len(source):
            ch = source[self.pos]
            if ch in " \t\r\n":
                self.advance()
                continue
            if source.startswith("//", self.pos):
                newline = source.find("\n", self.pos)
                self.pos = len(source) if newline < 0 else newline
                continue
            if source.startswith("/*", self.pos):
                end = source.find("*/", self.pos + 2)
                if end < 0:
                    raise FrontendSourceError(f"未闭合的块注释（line {self.line}）")
                self.advance(end + 2 - self.pos)
                continue
            break

    def read_string(self) -> tuple[str, int]:
        """读取一个 JS 字符串字面量并解码转义，返回 (文本, 起始行号)。"""
        source = self.source
        if self.peek() not in _STRING_QUOTES:
            raise FrontendSourceError(f"line {self.line} 处不是字符串字面量")
        quote = self.peek()
        start_line = self.line
        self.advance()
        chars: list[str] = []
        while True:
            if self.at_end():
                raise FrontendSourceError(f"line {start_line} 开始的字符串未闭合")
            ch = source[self.pos]
            if ch == quote:
                self.advance()
                return "".join(chars), start_line
            if ch == "\n":
                raise FrontendSourceError(f"line {start_line} 开始的字符串出现裸换行（语法上不可能）")
            if ch != "\\":
                chars.append(ch)
                self.advance()
                continue
            # 转义序列
            self.advance()
            if self.at_end():
                raise FrontendSourceError(f"line {start_line} 开始的字符串以孤立反斜杠结尾")
            esc = source[self.pos]
            if esc in "\\\"'":
                chars.append(esc)
                self.advance()
            elif esc == "n":
                chars.append("\n")
                self.advance()
            elif esc == "r":
                chars.append("\r")
                self.advance()
            elif esc == "t":
                chars.append("\t")
                self.advance()
            elif esc == "b":
                chars.append("\b")
                self.advance()
            elif esc == "f":
                chars.append("\f")
                self.advance()
            elif esc == "v":
                chars.append("\v")
                self.advance()
            elif esc == "0":
                chars.append("\0")
                self.advance()
            elif esc == "x":
                self.advance()
                chars.append(chr(int(self._read_hex(2, start_line), 16)))
            elif esc == "u":
                self.advance()
                if self.peek() == "{":
                    self.advance()
                    end = source.find("}", self.pos)
                    if end < 0:
                        raise FrontendSourceError(f"line {start_line} 的 \\u{{...}} 未闭合")
                    chars.append(chr(int(source[self.pos : end], 16)))
                    self.advance(end + 1 - self.pos)
                else:
                    chars.append(chr(int(self._read_hex(4, start_line), 16)))
            elif esc == "\r":
                # 行继续符（CRLF / CR）
                self.advance()
                if self.peek() == "\n":
                    self.advance()
            elif esc == "\n":
                self.advance()
            else:
                # JS 非严格模式下的身份转义：\X -> X
                chars.append(esc)
                self.advance()

    def _read_hex(self, count: int, start_line: int) -> str:
        digits = self.source[self.pos : self.pos + count]
        if len(digits) != count or any(c not in "0123456789abcdefABCDEF" for c in digits):
            raise FrontendSourceError(f"line {start_line} 的 Unicode/HEX 转义非法: {digits!r}")
        self.advance(count)
        return digits


@dataclass(frozen=True)
class ObjectProperty:
    """对象字面量中的一条属性（词典条目或意外内容）。"""

    kind: str  # "pair" | "spread" | "non-literal" | "unexpected"
    line: int
    key: str | None = None
    value: str | None = None
    text: str = ""


@dataclass(frozen=True)
class DictionaryEntry:
    """词典里的一条 "中文": "English" 词条。"""

    dictionary: str
    key: str
    value: str
    line: int


_DECLARATION_TEMPLATE = r"\b(?:export\s+)?(?:const|let|var)\s+{name}\b"


def _find_object_literal(scanner: _Scanner, source: str, name: str) -> None:
    """把 scanner 定位到 ``const NAME ... = {`` 的 ``{`` 之后。"""
    match = re.search(_DECLARATION_TEMPLATE.format(name=re.escape(name)), source)
    if match is None:
        raise FrontendSourceError(f"未找到声明 {name}（期望形如 const {name}: Record<string, string> = {{...}}）")
    scanner.pos = match.end()
    scanner.line = source.count("\n", 0, scanner.pos) + 1
    while not scanner.at_end() and source[scanner.pos] != "=":
        if source[scanner.pos] in ";}":
            raise FrontendSourceError(f"{name} 声明后没有对象字面量")
        scanner.advance()
    scanner.advance()  # '='
    scanner.skip_ignorable()
    if scanner.peek() != "{":
        raise FrontendSourceError(f"{name} 的 = 之后不是对象字面量")
    scanner.advance()  # '{'


def _skip_expression(scanner: _Scanner) -> str:
    """扫描一段表达式原文，停在顶层 ',' 或 '}'（不消费分隔符）。"""
    source = scanner.source
    start = scanner.pos
    depth = 0
    while not scanner.at_end():
        ch = source[scanner.pos]
        if ch in _STRING_QUOTES:
            scanner.read_string()
            continue
        if ch == "`":
            _skip_template(scanner)
            continue
        if source.startswith("//", scanner.pos):
            newline = source.find("\n", scanner.pos)
            scanner.pos = len(source) if newline < 0 else newline
            continue
        if source.startswith("/*", scanner.pos):
            end = source.find("*/", scanner.pos + 2)
            if end < 0:
                raise FrontendSourceError(f"line {scanner.line} 的块注释未闭合")
            scanner.advance(end + 2 - scanner.pos)
            continue
        if ch in "([{":
            depth += 1
        elif ch in ")]}":
            if depth == 0:
                return source[start : scanner.pos]
            depth -= 1
        elif ch == "," and depth == 0:
            return source[start : scanner.pos]
        scanner.advance()
    return source[start : scanner.pos]


def _skip_template(scanner: _Scanner) -> None:
    """跳过整个模板字符串（含嵌套 ``${...}``）。"""
    source = scanner.source
    start_line = scanner.line
    scanner.advance()  # '`'
    while not scanner.at_end():
        ch = source[scanner.pos]
        if ch == "\\":
            scanner.advance(2)
            continue
        if ch == "`":
            scanner.advance()
            return
        if ch == "$" and source.startswith("${", scanner.pos):
            scanner.advance(2)
            depth = 0
            while not scanner.at_end():
                inner = source[scanner.pos]
                if inner in _STRING_QUOTES:
                    scanner.read_string()
                    continue
                if inner == "`":
                    _skip_template(scanner)
                    continue
                if source.startswith("//", scanner.pos):
                    newline = source.find("\n", scanner.pos)
                    scanner.pos = len(source) if newline < 0 else newline
                    continue
                if source.startswith("/*", scanner.pos):
                    end = source.find("*/", scanner.pos + 2)
                    if end < 0:
                        raise FrontendSourceError(f"line {scanner.line} 的块注释未闭合")
                    scanner.advance(end + 2 - scanner.pos)
                    continue
                if inner == "{":
                    depth += 1
                elif inner == "}":
                    if depth == 0:
                        scanner.advance()
                        break
                    depth -= 1
                scanner.advance()
            continue
        scanner.advance()
    raise FrontendSourceError(f"line {start_line} 开始的模板字符串未闭合")


def parse_named_object(source: str, name: str) -> tuple[list[ObjectProperty], int]:
    """解析名为 name 的 ``Record<string, string>`` 对象字面量。"""
    scanner = _Scanner(source)
    _find_object_literal(scanner, source, name)
    properties: list[ObjectProperty] = []
    while True:
        scanner.skip_ignorable()
        if scanner.at_end():
            raise FrontendSourceError(f"{name} 对象字面量未闭合")
        ch = scanner.peek()
        if ch == "}":
            scanner.advance()
            return properties, scanner.line
        if ch == ",":
            scanner.advance()
            continue
        line = scanner.line
        if source.startswith("...", scanner.pos):
            scanner.advance(3)
            text = _skip_expression(scanner).strip()
            properties.append(ObjectProperty(kind="spread", line=line, text=text))
        elif ch in _STRING_QUOTES:
            key, line = scanner.read_string()
            scanner.skip_ignorable()
            if scanner.peek() != ":":
                text = _skip_expression(scanner).strip()
                properties.append(ObjectProperty(kind="unexpected", line=line, key=key, text=text))
            else:
                scanner.advance()  # ':'
                scanner.skip_ignorable()
                if scanner.peek() in _STRING_QUOTES:
                    value, _ = scanner.read_string()
                    properties.append(ObjectProperty(kind="pair", line=line, key=key, value=value))
                else:
                    text = _skip_expression(scanner).strip()
                    properties.append(ObjectProperty(kind="non-literal", line=line, key=key, text=text))
        else:
            # 其它内容：简写属性 / 方法 / 计算属性等，按异常内容记录。
            text = _skip_expression(scanner).strip()
            properties.append(ObjectProperty(kind="unexpected", line=line, text=text))
        # 每条属性之后必须是 ',' 或 '}'；缺逗号说明 TS 源码本身有语法错误。
        scanner.skip_ignorable()
        if scanner.at_end() or scanner.peek() not in (",", "}"):
            raise FrontendSourceError(f"{name} line {line}: 属性结束后缺少逗号或闭括号")


@dataclass(frozen=True)
class Dictionaries:
    base: tuple[DictionaryEntry, ...]
    missing: tuple[DictionaryEntry, ...]
    export_spreads: tuple[str, ...]
    structural_problems: tuple[str, ...]

    @property
    def all_entries(self) -> tuple[DictionaryEntry, ...]:
        return self.base + self.missing

    def en(self) -> dict[str, str]:
        """按 ``EN = { ...EN_BASE, ...EN_MISSING }`` 语义合并后的英文词典。"""
        merged: dict[str, str] = {}
        for entry in self.all_entries:
            merged[entry.key] = entry.value
        return merged


def _read_text(path: Path) -> str:
    assert path.is_file(), f"缺少前端 i18n 源文件: {path}"
    return path.read_text(encoding="utf-8")


@lru_cache(maxsize=1)
def load_dictionaries() -> Dictionaries:
    en_source = _read_text(I18N_EN)
    missing_source = _read_text(I18N_MISSING)

    structural_problems: list[str] = []
    base_entries: list[DictionaryEntry] = []
    for prop in parse_named_object(en_source, "EN_BASE")[0]:
        if prop.kind == "pair":
            assert prop.key is not None and prop.value is not None
            base_entries.append(DictionaryEntry("EN_BASE", prop.key, prop.value, prop.line))
        else:
            structural_problems.append(f"EN_BASE line {prop.line}: 不是字符串键值对 ({prop.kind})")
    missing_entries: list[DictionaryEntry] = []
    for prop in parse_named_object(missing_source, "EN_MISSING")[0]:
        if prop.kind == "pair":
            assert prop.key is not None and prop.value is not None
            missing_entries.append(DictionaryEntry("EN_MISSING", prop.key, prop.value, prop.line))
        else:
            structural_problems.append(f"EN_MISSING line {prop.line}: 不是字符串键值对 ({prop.kind})")

    export_props = parse_named_object(en_source, "EN")[0]
    spreads: list[str] = []
    for prop in export_props:
        if prop.kind == "spread":
            spreads.append(prop.text)
        else:
            structural_problems.append(f"EN line {prop.line}: 期望 ...EN_BASE/...EN_MISSING 展开，实际 {prop.kind}")
    return Dictionaries(
        base=tuple(base_entries),
        missing=tuple(missing_entries),
        export_spreads=tuple(spreads),
        structural_problems=tuple(structural_problems),
    )


@lru_cache(maxsize=1)
def load_en_dictionary() -> dict[str, str]:
    """合并后的 EN 词典（按 ``{ ...EN_BASE, ...EN_MISSING }`` 语义缓存）。"""
    return load_dictionaries().en()


# ---------------------------------------------------------------------------
# 词典契约检查辅助
# ---------------------------------------------------------------------------


def malformed_reasons(entry: DictionaryEntry) -> list[str]:
    """判断词条是否畸形（压缩源码片段被误当成词条）。"""
    reasons: list[str] = []
    for role, text in (("key", entry.key), ("value", entry.value)):
        if "`" in text:
            reasons.append(f"{role} 含反引号")
        balanced, _leftover = strip_placeholders(text)
        if not balanced:
            reasons.append(f"{role} 的 ${{...}} 占位符未闭合")
    # 中文 UI key 不会出现 ASCII 分号；代码片段一定会有。
    if ";" in entry.key:
        reasons.append("key 含 ASCII 分号")
    for marker in _CODE_MARKERS:
        if marker in entry.key:
            reasons.append(f"key 含代码标记 {marker!r}")
    return reasons


_CODE_MARKERS = (
    "SP_",
    "DFL.",
    "className:",
    "toastError",
    "useCallback",
    "busyRef",
    "requestSeq",
    "const ",
    "return ",
    "=>",
)


def strip_placeholders(text: str) -> tuple[bool, str]:
    """去掉配平的 ``${...}`` 占位符；返回 (是否配平, 剩余文本)。"""
    depth = 0
    index = 0
    leftover: list[str] = []
    while index < len(text):
        if text.startswith("${", index):
            depth += 1
            index += 2
            continue
        ch = text[index]
        if depth:
            if ch == "}":
                depth -= 1
            index += 1
            continue
        leftover.append(ch)
        index += 1
    return depth == 0, "".join(leftover)


def entry_fingerprint(entry: DictionaryEntry) -> str:
    return hashlib.sha256((entry.key + "\x00" + entry.value).encode("utf-8")).hexdigest()


def duplicate_keys(entries: tuple[DictionaryEntry, ...] | list[DictionaryEntry]) -> dict[str, list[DictionaryEntry]]:
    grouped: dict[str, list[DictionaryEntry]] = {}
    for entry in entries:
        grouped.setdefault(entry.key, []).append(entry)
    return {key: items for key, items in grouped.items() if len(items) > 1}


def malformed_entries(dictionaries: Dictionaries) -> list[DictionaryEntry]:
    return [entry for entry in dictionaries.all_entries if malformed_reasons(entry)]


# ---------------------------------------------------------------------------
# 复刻 src/i18n.ts 的 translateString()，用于判断"引用是否可被翻译干净"
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TranslationRules:
    punctuation: dict[str, str]
    patterns: tuple[tuple[re.Pattern[str], str], ...]


_REGEX_LITERAL_FLAGS = "dgimsuvy"


def _read_regex_literal(scanner: _Scanner) -> tuple[str, str]:
    """读取 JS 正则字面量，返回 (pattern 源文本, flags)。"""
    source = scanner.source
    if scanner.peek() != "/":
        raise FrontendSourceError(f"line {scanner.line} 处期望正则字面量")
    scanner.advance()
    start = scanner.pos
    in_class = False
    while True:
        if scanner.at_end():
            raise FrontendSourceError(f"line {scanner.line} 的正则字面量未闭合")
        ch = source[scanner.pos]
        if ch == "\\":
            scanner.advance(2)
            continue
        if ch in "\r\n":
            raise FrontendSourceError(f"line {scanner.line} 的正则字面量出现裸换行")
        if in_class:
            if ch == "]":
                in_class = False
        elif ch == "[":
            in_class = True
        elif ch == "/":
            break
        scanner.advance()
    pattern = source[start : scanner.pos]
    scanner.advance()  # 结尾 '/'
    flags_start = scanner.pos
    while not scanner.at_end() and source[scanner.pos] in _REGEX_LITERAL_FLAGS:
        scanner.advance()
    return pattern, source[flags_start : scanner.pos]


_JS_REPLACEMENT_GROUP_RE = re.compile(r"\$(\d+)")


def _to_python_replacement(replacement: str) -> str:
    """把 JS String.replace 的 $n / $& 替换模板转换成 Python re.sub 语法。"""
    return _JS_REPLACEMENT_GROUP_RE.sub(lambda m: "\\g<" + m.group(1) + ">", replacement).replace("$&", "\\g<0>")


@lru_cache(maxsize=1)
def load_translation_rules() -> TranslationRules:
    source = _read_text(I18N_TS)
    punctuation_entries = parse_named_object(source, "punctuation")[0]
    punctuation: dict[str, str] = {}
    for prop in punctuation_entries:
        if prop.kind != "pair" or prop.key is None or prop.value is None:
            raise FrontendSourceError(f"i18n.ts punctuation line {prop.line}: 不是字符串键值对")
        punctuation[prop.key] = prop.value

    match = re.search(r"const rules\s*:\s*Array<\[RegExp,\s*string\]>\s*=\s*\[", source)
    if match is None:
        raise FrontendSourceError("i18n.ts 中未找到 translatePatterns 的 rules 数组")
    scanner = _Scanner(source, pos=match.end(), line=source.count("\n", 0, match.end()) + 1)
    patterns: list[tuple[re.Pattern[str], str]] = []
    while True:
        scanner.skip_ignorable()
        if scanner.at_end():
            raise FrontendSourceError("i18n.ts rules 数组未闭合")
        if scanner.peek() == "]":
            scanner.advance()
            break
        if scanner.peek() == ",":
            scanner.advance()
            continue
        if scanner.peek() != "[":
            raise FrontendSourceError(f"i18n.ts rules line {scanner.line}: 期望 [RegExp, string] 元组")
        scanner.advance()  # '['
        scanner.skip_ignorable()
        pattern_source, flags = _read_regex_literal(scanner)
        scanner.skip_ignorable()
        if scanner.peek() != ",":
            raise FrontendSourceError(f"i18n.ts rules line {scanner.line}: 正则后缺少逗号")
        scanner.advance()
        scanner.skip_ignorable()
        replacement, _line = scanner.read_string()
        scanner.skip_ignorable()
        if scanner.peek() != "]":
            raise FrontendSourceError(f"i18n.ts rules line {scanner.line}: 元组未以 ] 结束")
        scanner.advance()
        py_flags = 0
        if "i" in flags:
            py_flags |= re.IGNORECASE
        if "m" in flags:
            py_flags |= re.MULTILINE
        if "s" in flags:
            py_flags |= re.DOTALL
        # JS 允许 \/ 转义斜杠；Python 里同样合法，但显式换成 / 更稳妥。
        pattern_source = pattern_source.replace("\\/", "/")
        patterns.append((re.compile(pattern_source, py_flags), _to_python_replacement(replacement)))
    return TranslationRules(punctuation=punctuation, patterns=tuple(patterns))


def _cjk_count(text: str) -> int:
    return len(CJK_RE.findall(text))


def _phrase_keys(en: dict[str, str], predicate) -> tuple[str, ...]:
    """按 (长度, CJK 字符数) 降序排列短语 key；等长时保持词典插入顺序（稳定排序）。"""
    keys = [key for key in en if len(key) > 1 and predicate(key)]
    return tuple(sorted(keys, key=lambda key: (len(key), _cjk_count(key)), reverse=True))


@lru_cache(maxsize=1)
def raw_phrase_keys() -> tuple[str, ...]:
    """含全角标点的短语 key：在标点归一化前先按原文匹配。"""
    return _phrase_keys(load_en_dictionary(), lambda key: bool(FULLWIDTH_RE.search(key)))


@lru_cache(maxsize=1)
def phrase_keys() -> tuple[str, ...]:
    """全部含中文的短语 key：用于归一化后的短语级兜底。"""
    return _phrase_keys(load_en_dictionary(), lambda key: bool(CJK_RE.search(key)))


def _replace_phrases(output: str, keys: tuple[str, ...], en: dict[str, str]) -> str:
    for key in keys:
        if key in output:
            output = output.replace(key, en[key])
    return output


def translate_string(text: str, rules: TranslationRules) -> str:
    """与 src/i18n.ts translateString() 等价的最小实现。

    顺序：原文精确 → 原文全角短语 → 动态正则（含标点归一化）→ 归一化精确 → 短语兜底。
    """
    if not text or not CJK_RE.search(text):
        return text
    en = load_en_dictionary()
    exact = en.get(text)
    if exact is not None:
        return exact
    if len(text) == 1 and text in rules.punctuation:
        return rules.punctuation[text]
    output = _replace_phrases(text, raw_phrase_keys(), en)
    for pattern, replacement in rules.patterns:
        output = pattern.sub(replacement, output)
    if output != text and not CJK_RE.search(output):
        return output
    normalized_exact = en.get(output)
    if normalized_exact is not None:
        return normalized_exact
    return _replace_phrases(output, phrase_keys(), en)


def is_translatable(text: str, rules: TranslationRules) -> bool:
    return not CJK_RE.search(translate_string(text, rules))


# ---------------------------------------------------------------------------
# index.tsx 字面量提取（字符串 / 模板字符串 / translateString 显式参数）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class JsLiteral:
    kind: str  # "string" | "template"
    text: str
    line: int


_IDENTIFIER_CHARS = re.compile(r"[A-Za-z0-9_$]")

# 这些前置 token 之后出现的 '/' 视为正则字面量开头，否则视为除号。
_REGEX_PRECEDING_TOKENS = frozenset(
    {
        None,
        "(",
        "[",
        "{",
        ",",
        ";",
        ":",
        "?",
        "=",
        "!",
        "&",
        "|",
        "+",
        "-",
        "*",
        "%",
        "^",
        "~",
        "<",
        ">",
        "=>",
        "return",
        "typeof",
        "instanceof",
        "in",
        "of",
        "new",
        "delete",
        "void",
        "throw",
        "case",
        "do",
        "else",
        "yield",
        "await",
    }
)


class _LiteralScanner:
    """扫描编译后的 JS/TSX，收集字符串字面量与模板字符串原文。"""

    def __init__(self, source: str) -> None:
        self.scanner = _Scanner(source)
        self.literals: list[JsLiteral] = []

    def scan(self) -> list[JsLiteral]:
        self._scan_code(in_template_expression=False)
        return self.literals

    def _scan_code(self, in_template_expression: bool) -> None:
        scanner = self.scanner
        source = scanner.source
        previous: str | None = None
        brace_depth = 0
        while True:
            scanner.skip_ignorable()
            if scanner.at_end():
                if in_template_expression:
                    raise FrontendSourceError("模板字符串 ${...} 表达式未闭合")
                return
            ch = source[scanner.pos]
            if in_template_expression:
                if ch == "{":
                    brace_depth += 1
                    scanner.advance()
                    previous = "{"
                    continue
                if ch == "}":
                    scanner.advance()
                    if brace_depth == 0:
                        return
                    brace_depth -= 1
                    previous = "}"
                    continue
            if ch in _STRING_QUOTES:
                line = scanner.line
                text, _line = scanner.read_string()
                self.literals.append(JsLiteral("string", text, line))
                previous = "string"
                continue
            if ch == "`":
                line = scanner.line
                raw_inner = self._read_template()
                self.literals.append(JsLiteral("template", raw_inner, line))
                previous = "template"
                continue
            if ch == "/" and previous in _REGEX_PRECEDING_TOKENS:
                if not (source.startswith("//", scanner.pos) or source.startswith("/*", scanner.pos)):
                    _read_regex_literal(scanner)
                    previous = "regex"
                    continue
            if _IDENTIFIER_CHARS.match(ch):
                start = scanner.pos
                while not scanner.at_end() and _IDENTIFIER_CHARS.match(source[scanner.pos]):
                    scanner.advance()
                previous = source[start : scanner.pos]
                continue
            if ch == "=" and source.startswith("=>", scanner.pos):
                scanner.advance(2)
                previous = "=>"
                continue
            scanner.advance()
            previous = ch

    def _read_template(self) -> str:
        """读取模板字符串，登记内部嵌套的字面量，返回反引号之间的源码原文。"""
        scanner = self.scanner
        source = scanner.source
        start_line = scanner.line
        scanner.advance()  # 开头的 '`'
        raw_start = scanner.pos
        while True:
            if scanner.at_end():
                raise FrontendSourceError(f"line {start_line} 开始的模板字符串未闭合")
            ch = source[scanner.pos]
            if ch == "\\":
                scanner.advance(2)
                continue
            if ch == "`":
                raw_inner = source[raw_start : scanner.pos]
                scanner.advance()
                return raw_inner
            if ch == "$" and source.startswith("${", scanner.pos):
                scanner.advance(2)
                self._scan_code(in_template_expression=True)
                continue
            scanner.advance()


_TRANSLATE_STRING_LITERAL_ARG_RE = re.compile(
    r"translateString\(\s*(?P<literal>\"(?:[^\"\\\n]|\\.)*\"|'(?:[^'\\\n]|\\.)*')\s*\)"
)


@dataclass(frozen=True)
class IndexSources:
    source: str
    strings: tuple[JsLiteral, ...]
    templates: tuple[JsLiteral, ...]
    explicit_translate_string_arguments: tuple[str, ...]


@lru_cache(maxsize=1)
def load_index_sources() -> IndexSources:
    source = _read_text(INDEX_TSX)
    literals = _LiteralScanner(source).scan()
    strings = tuple(literal for literal in literals if literal.kind == "string")
    templates = tuple(literal for literal in literals if literal.kind == "template")
    explicit_arguments: list[str] = []
    for match in _TRANSLATE_STRING_LITERAL_ARG_RE.finditer(source):
        literal_source = match.group("literal")
        scanner = _Scanner(literal_source)
        text, _line = scanner.read_string()
        explicit_arguments.append(text)
    return IndexSources(
        source=source,
        strings=strings,
        templates=templates,
        explicit_translate_string_arguments=tuple(explicit_arguments),
    )


_TEMPLATE_ESCAPE_RE = re.compile(r"\\(u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|[nrtbfv0\\`'\"])")
_LOOSE_ESCAPES = {
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "b": "\b",
    "f": "\f",
    "v": "\v",
    "0": "\0",
    "\\": "\\",
    "`": "`",
    "'": "'",
    '"': '"',
}


def _decode_template_escapes(text: str) -> str:
    """宽松解码模板字符串原文里的转义（用于与词典 key 做候选比对）。"""

    def replace(match: re.Match[str]) -> str:
        token = match.group(1)
        if token.startswith("u{"):
            return chr(int(token[2:-1], 16))
        if token.startswith(("u", "x")):
            return chr(int(token[1:], 16))
        return _LOOSE_ESCAPES.get(token, token)

    return _TEMPLATE_ESCAPE_RE.sub(replace, text)


def _template_key_variants(raw_inner: str) -> set[str]:
    """模板字符串原文与词典 key 的候选归一化形式。

    index.tsx 是编译产物：有的模板里中文被 ``\\uXXXX`` 转义，有的把多行
    模板压成一行，词典 key 也可能保存"转义形式"或"真实字符形式"。
    这里生成若干等价形式做宽松命中，避免误报。
    """
    decoded = _decode_template_escapes(raw_inner)
    variants = {
        raw_inner,
        decoded,
        # 真实换行 <-> 转义形式互换
        raw_inner.replace("\r\n", "\n").replace("\n", "\\n"),
        decoded.replace("\r\n", "\n").replace("\n", "\\n"),
    }
    return {variant for variant in variants if variant}


def untranslated_ui_literals(index: IndexSources, rules: TranslationRules) -> tuple[str, ...]:
    """index.tsx 中翻译后仍残留中文的普通字符串字面量（去重排序）。"""
    gaps = {
        literal.text
        for literal in index.strings
        if CJK_RE.search(literal.text) and not is_translatable(literal.text, rules)
    }
    return tuple(sorted(gaps))


def untranslated_explicit_arguments(index: IndexSources, rules: TranslationRules) -> tuple[str, ...]:
    gaps = {
        argument
        for argument in index.explicit_translate_string_arguments
        if CJK_RE.search(argument) and not is_translatable(argument, rules)
    }
    return tuple(sorted(gaps))


def template_glossary_matches(index: IndexSources) -> tuple[int, int]:
    """返回 (模板字面量总数, 能在词典里找到对应 key 的模板数)。"""
    en = load_dictionaries().en()
    total = 0
    matched = 0
    for literal in index.templates:
        variants = _template_key_variants(literal.text)
        if not any(CJK_RE.search(variant) for variant in variants):
            continue
        total += 1
        if variants & en.keys():
            matched += 1
    return total, matched


def _fill_template_expressions(raw_inner: str, placeholder: str = "3") -> str:
    """把模板字符串里的 ``${...}`` 整段替换成占位符。

    占位符默认用数字 ``3``：翻译规则里的计数/时间模板都按 ``\\d+`` 匹配，
    这样既能验证模板静态片段可翻译，又不会把表达式里的用户数据当成待翻译文案。
    """
    source = raw_inner
    output: list[str] = []
    pos = 0
    scanner = _Scanner(source)
    while pos < len(source):
        if not source.startswith("${", pos):
            output.append(source[pos])
            pos += 1
            continue
        output.append(placeholder)
        pos += 2
        depth = 0
        while pos < len(source):
            ch = source[pos]
            if ch in _STRING_QUOTES:
                scanner.pos = pos
                scanner.line = source.count("\n", 0, pos) + 1
                scanner.read_string()
                pos = scanner.pos
                continue
            if ch == "`":
                scanner.pos = pos
                scanner.line = source.count("\n", 0, pos) + 1
                _skip_template(scanner)
                pos = scanner.pos
                continue
            if source.startswith("//", pos):
                newline = source.find("\n", pos)
                pos = len(source) if newline < 0 else newline
                continue
            if source.startswith("/*", pos):
                end = source.find("*/", pos + 2)
                if end < 0:
                    pos = len(source)
                    break
                pos = end + 2
                continue
            if ch == "{":
                depth += 1
                pos += 1
                continue
            if ch == "}":
                pos += 1
                if depth == 0:
                    break
                depth -= 1
                continue
            pos += 1
    return "".join(output)


def template_literal_translation_problems(index: IndexSources, rules: TranslationRules) -> list[tuple[int, str, str]]:
    """返回模板字符串在占位符替换后仍残留中文的条目：``(line, filled, output)``。"""
    problems: list[tuple[int, str, str]] = []
    for literal in index.templates:
        filled = _decode_template_escapes(_fill_template_expressions(literal.text))
        if not CJK_RE.search(filled):
            continue
        output = translate_string(filled, rules)
        if CJK_RE.search(output):
            problems.append((literal.line, filled, output))
    return problems


# ---------------------------------------------------------------------------
# 1) 词典可解析性与契约
# ---------------------------------------------------------------------------


def test_dictionary_files_parse_with_expected_shape() -> None:
    dictionaries = load_dictionaries()
    assert not dictionaries.structural_problems, "词典存在非字符串键值对/意外语法:\n" + "\n".join(
        dictionaries.structural_problems
    )
    assert len(dictionaries.base) >= 200, f"EN_BASE 词条过少: {len(dictionaries.base)}"
    assert len(dictionaries.missing) >= 800, f"EN_MISSING 词条过少: {len(dictionaries.missing)}"
    assert dictionaries.export_spreads == ("EN_BASE", "EN_MISSING"), (
        "src/i18n.en.ts 的 EN 必须按顺序合并 { ...EN_BASE, ...EN_MISSING }，"
        f"实际: {dictionaries.export_spreads!r}"
    )
    _require(
        _read_text(I18N_EN),
        r'import\s*\{[^}]*\bEN_MISSING\b[^}]*\}\s*from\s*"\./i18n\.missing"',
        "i18n.en.ts 从 ./i18n.missing 引入 EN_MISSING",
    )


def test_english_dictionary_values_are_non_empty_translations() -> None:
    problems: list[str] = []
    for entry in load_dictionaries().all_entries:
        location = f"{entry.dictionary} line {entry.line}"
        if not entry.key.strip():
            problems.append(f"{location}: 空 key")
        if not entry.value.strip():
            problems.append(f"{location}: 空英文值（key={entry.key!r}）")
        # "key 映射回中文原文"（含仅空白差异）说明未翻译。
        if entry.value.strip() == entry.key.strip():
            problems.append(f"{location}: 值与中文 key 相同（未翻译）: {entry.key!r}")
        if CJK_RE.search(entry.value):
            problems.append(f"{location}: 英文值残留中文（key={entry.key!r}, value={entry.value!r}）")
    assert not problems, "英文词典值不满足契约:\n" + "\n".join(problems)


def test_no_new_duplicate_keys_in_a_single_dictionary() -> None:
    dictionaries = load_dictionaries()
    base_duplicates = duplicate_keys(dictionaries.base)
    assert not base_duplicates, "EN_BASE 内出现重复 key（JS 对象字面量会静默去重）:\n" + "\n".join(
        f"  {key!r} -> lines {[entry.line for entry in entries]}"
        for key, entries in sorted(base_duplicates.items())
    )
    missing_duplicates = duplicate_keys(dictionaries.missing)
    new_duplicates = sorted(set(missing_duplicates) - KNOWN_DUPLICATE_KEYS)
    assert not new_duplicates, "EN_MISSING 新增了重复 key:\n" + "\n".join(
        f"  {key!r} -> lines {[entry.line for entry in missing_duplicates[key]]}"
        for key in new_duplicates
    )
    if set(missing_duplicates) & KNOWN_DUPLICATE_KEYS:
        warnings_message(  # 仅提示存量重复 key，不失败。
            "EN_MISSING 仍有 %d 个存量重复 key（%s）"
            % (
                len(set(missing_duplicates) & KNOWN_DUPLICATE_KEYS),
                "、".join(sorted(set(missing_duplicates) & KNOWN_DUPLICATE_KEYS)),
            )
        )


def test_dictionary_overrides_are_known() -> None:
    dictionaries = load_dictionaries()
    base_by_key = {entry.key: entry for entry in dictionaries.base}
    missing_by_key = {entry.key: entry for entry in dictionaries.missing}
    overlap = sorted(set(base_by_key) & set(missing_by_key))
    new_overlaps = sorted(set(overlap) - KNOWN_CROSS_DICT_OVERLAP)
    assert not new_overlaps, "EN_MISSING 新增覆盖 EN_BASE 的 key（请确认是否有意）:\n" + "\n".join(
        f"  {key!r}" for key in new_overlaps
    )
    conflicts = [
        key
        for key in overlap
        if base_by_key[key].value != missing_by_key[key].value
    ]
    if conflicts:
        warnings_message(
            "EN_MISSING 覆盖 EN_BASE 且英文值不同: %s"
            % "、".join(f"{key!r} ({base_by_key[key].value!r} -> {missing_by_key[key].value!r})" for key in conflicts)
        )


def test_no_new_malformed_dictionary_entries() -> None:
    malformed = malformed_entries(load_dictionaries())
    fingerprints = {entry_fingerprint(entry): entry for entry in malformed}
    new_malformed = [entry for fingerprint, entry in fingerprints.items() if fingerprint not in KNOWN_MALFORMED_ENTRY_FINGERPRINTS]
    new_malformed.sort(key=lambda entry: (entry.dictionary, entry.line))
    details = []
    for entry in new_malformed:
        details.append(
            f"  {entry.dictionary} line {entry.line}: key={entry.key[:80]!r}... "
            f"reasons={malformed_reasons(entry)}"
        )
    assert not new_malformed, (
        "词典出现新的畸形条目（疑似把压缩源码片段当成词条）:\n" + "\n".join(details)
    )
    remaining = len(set(fingerprints) & KNOWN_MALFORMED_ENTRY_FINGERPRINTS)
    if remaining:
        warnings_message(f"词典仍保留 {remaining} 条 v0.28.0 存量畸形条目（运行时不会命中，可安全删除）")


# ---------------------------------------------------------------------------
# 2) index.tsx 引用覆盖率
# ---------------------------------------------------------------------------


def test_explicit_translateString_arguments_are_translatable() -> None:
    rules = load_translation_rules()
    index = load_index_sources()
    explicit = index.explicit_translate_string_arguments
    assert len(explicit) >= 40, (
        f"只找到 {len(explicit)} 个 translateString(\"...\") 字面量参数，"
        "index.tsx 结构可能已变化，扫描器需要同步更新"
    )
    gaps = set(untranslated_explicit_arguments(index, rules))
    new_gaps = sorted(gaps - KNOWN_UNTRANSLATED_EXPLICIT_ARGUMENTS)
    assert not new_gaps, (
        "以下 translateString(...) 显式参数没有精确英文词条、也无法被动态规则翻译：\n"
        + "\n".join(f"  {text!r}" for text in new_gaps)
    )
    if gaps:
        warnings_message(
            "仍有 %d 个存量 translateString(...) 显式参数无法翻译干净: %s"
            % (len(gaps), "、".join(repr(text) for text in sorted(gaps)))
        )


def test_plain_ui_literals_are_covered_by_glossary() -> None:
    rules = load_translation_rules()
    index = load_index_sources()
    plain_cjk = {literal.text for literal in index.strings if CJK_RE.search(literal.text)}
    assert len(plain_cjk) >= 800, (
        f"只提取到 {len(plain_cjk)} 条中文普通字符串字面量，index.tsx 扫描可能失效"
    )
    gaps = set(untranslated_ui_literals(index, rules))
    new_gaps = sorted(gaps - KNOWN_UNTRANSLATED_LITERALS)
    assert not new_gaps, (
        "src/index.tsx 新增了词典未覆盖、动态兜底也翻译不干净的中文界面字面量，"
        "请同步补充 src/i18n.en.ts / src/i18n.missing.ts：\n"
        + "\n".join(f"  {text!r}" for text in new_gaps)
    )
    covered = len(plain_cjk) - len(gaps)
    coverage = covered / len(plain_cjk)
    assert coverage >= 0.90, (
        f"中文界面字面量精确+兜底覆盖率跌破 90%：{covered}/{len(plain_cjk)} = {coverage:.1%}"
    )


def test_all_current_plain_ui_literals_translate_cleanly() -> None:
    """v0.58.22：当前 1298+ 条普通字符串字面量必须全部可翻译，不允许存量缺口回归。"""
    rules = load_translation_rules()
    index = load_index_sources()
    plain_cjk = {literal.text for literal in index.strings if CJK_RE.search(literal.text)}
    assert len(plain_cjk) >= 1298, (
        f"中文普通字符串字面量数量异常偏低：{len(plain_cjk)}（v0.58.21 基线 1298）"
    )
    gaps = set(untranslated_ui_literals(index, rules))
    assert not gaps, (
        "以下普通字符串字面量翻译后仍残留中文（违反 1298 条零缺口基线）：\n"
        + "\n".join(f"  {text!r} -> {translate_string(text, rules)!r}" for text in sorted(gaps))
    )


def test_template_literal_glossary_coverage_is_reported() -> None:
    """模板字面量（含 ${...} 插值）的源码级词表覆盖率只报告、不强制。"""
    index = load_index_sources()
    total, matched = template_glossary_matches(index)
    assert total >= 150, f"只提取到 {total} 个含中文的模板字符串，扫描器可能需要更新"
    assert matched >= 40, (
        f"模板字符串源码级命中词典的数量异常偏低：{matched}/{total}；"
        "若确认是词典大改，请同步更新本测试的基线"
    )
    warnings_message(
        "模板字符串源码级词表覆盖: %d/%d (%.1f%%)；其余依赖 translateString() 的正则/短语兜底"
        % (matched, total, (100.0 * matched / total) if total else 0.0)
    )


# QA 实测动态模板（v0.58.22）：全角标点/数字插值必须整句翻译，不能中英混排。
QA_DYNAMIC_TRANSLATIONS = {
    "已从香蕉网安装 Mod：TestMod": "Mod installed from GameBanana: TestMod",
    "已从 N 网安装 Mod：TestMod": "Mod installed from Nexus Mods: TestMod",
    "已从链接安装 Mod：TestMod": "Mod installed from link: TestMod",
    "已恢复 2 个存档文件": "Restored 2 save files",
    "备份已导出：/tmp/a.zip": "Backup exported: /tmp/a.zip",
    "备份已导出: /tmp/a.zip": "Backup exported: /tmp/a.zip",
    "发现 3 个游戏可更新，可在「已安装」页更新": "Found 3 games can be updated; open the Installed tab.",
    "确定卸载「Hades」吗？": "Uninstall “Hades”?",
    "确定移除「Task」吗？\n\n只移除任务记录，不删除已下载文件。": (
        "Remove “Task”?\n\nOnly the task record will be removed; downloaded files are kept."
    ),
    "已开始更新 2 个游戏，失败 1 个": "Started updating 2 games, 1 failed",
    "已开始更新 2 个游戏": "Started updating 2 games",
    "发现 2 个可更新的游戏": "Found 2 games with updates",
    "第 2 页": "Page 2",
    "正在更新第 1/3 个：ModName": "Updating 1 / 3: ModName",
    "第 1/3 个：ModName": "Item 1 / 3: ModName",
    "工坊条目 12345": "Workshop item 12345",
    "使用手机迅雷 App扫描二维码登录；扫码失败时仍可手动填写下方登录凭据。": (
        "Scan the QR code with the Xunlei App to sign in; "
        "if scanning fails, you can still enter the credentials below manually."
    ),
    "有效期至 2026-12-18 12:00": "Valid until 2026-12-18 12:00",
    "检查结果：token invalid": "Check result: token invalid",
    "登录有效：alice": "Signed in: alice",
    "登录有效": "Signed in",
    "登录无效：token expired": "Sign-in invalid: token expired",
    " · 容量 5/10": " · Capacity 5/10",
    "下载目录已切换到：/tmp/dl": "Download folder switched to: /tmp/dl",
    "安装目录已切换到：/tmp/inst": "Install folder switched to: /tmp/inst",
    "循环依赖：": "Circular dependencies: ",
    # 等长短语按 CJK 字符数优先（“检查更新失败” 6 CJK vs “更新失败: ” 4 CJK），
    # 否则会被短词截胡成 “CheckUpdate failed: timeout”。
    "检查更新失败: timeout": "Update check failed: timeout",
}

# 弹窗/提示动态片段：不要求逐字英文，但必须无中文残留（用户数据使用 ASCII 占位）。
DYNAMIC_FRAGMENT_CASES = (
    "当前 5 GB · 最新 6 GB",
    "安装目录占用：5 GB",
    "Proton 前缀（compatdata）另占 2 GB，可选择一并删除。",
    "连 Proton 前缀一起删（2 GB）",
    "检测到 Hades 有新版本。\n当前 5 GB · 最新 6 GB\n\n"
    "更新会重新下载最新版本并覆盖安装（等同于重新安装）：安装目录里的旧游戏文件会被替换。\n"
    "本地存档与云存档不会被删除；更新期间请先退出游戏。\n\n是否开始更新？",
    "将依次重新下载并覆盖安装 3 个有更新的游戏（等同于重新安装）：安装目录里的旧游戏文件会被替换。\n"
    "本地存档与云存档不会被删除；更新期间请先退出游戏。\n\n是否开始更新？",
    "模拟器：RetroArch",
    "\n提示：Install emulator",
    "\n\n环境检查：\n⚠ Missing BIOS",
    "阶段：解析链接",
    "阶段：下载",
    "阶段：解压",
    "阶段：安装",
    "原因：Download failed",
    "任务诊断：TaskName",
    "❌ Game · 需重下",
    "…另有 2 个",
    "可修复 2 个",
    "需重下 2 个，可点下方「重新下载」",
    "重新下载（2）",
    "共 3 个游戏，正常 2 个，异常 1 个。",
    "需要重新下载安装。",
    "已执行修复。",
    "安装完整，无需修复。",
    "校验发现问题，请打开目录检查。",
    "✅ 安装目录：OK",
    "修复完成：成功 2 个，失败 1 个",
    "已修复 2 个游戏",
    "已开始重新下载 2 个，失败 1 个",
    "已开始重新下载 2 个游戏",
    "已开始更新 2 个游戏，失败 1 个",
    "已开始更新 2 个游戏",
    "已卸载：Hades",
    "已开始更新：Hades",
    "已从链接安装 Mod Test",
    "已从香蕉网安装 Mod：Test",
    "已从 N 网安装 Mod：Test",
    "已恢复 2 个存档文件",
    "备份已导出：/tmp/a.zip (12 MB)",
    "发现 3 个游戏可更新，可在「已安装」页更新",
    "确定卸载「Hades」吗？\n\n安装目录占用：5 GB\n/games/hades\n\n"
    "Proton 前缀（compatdata）另占 2 GB，可选择一并删除。",
    "下载：未知 → /tmp/dl\n安装：未知 → /tmp/inst\n模拟器：RetroArch\n\n提示：setup\n\n环境检查：\n⚠ Missing BIOS",
    "共 3 个游戏，正常 2 个，异常 1 个。\n❌ Game · 需重下\n…另有 2 个\n\n可修复 2 个\n\n需重下 2 个，可点下方「重新下载」",
    "✅ 安装目录：OK\n❌ 可执行文件：missing\n需要重新下载安装。",
    "检测到 2 个本地文件与云端版本冲突，请选择处理方式：\n冲突文件（显示前 2 个，共 5 个）\n…另有 3 个冲突未显示",
    "恢复 2 个，跳过 1 个，保留两份 1 个\n，覆盖前已备份 2 个同名路径",
)


def test_qa_dynamic_templates_translate_cleanly() -> None:
    """QA 实测动态模板必须整句翻译干净，不允许中英混排或中文残留。"""
    rules = load_translation_rules()
    problems: list[str] = []
    for source, expected in QA_DYNAMIC_TRANSLATIONS.items():
        output = translate_string(source, rules)
        if output != expected:
            problems.append(f"  {source!r}\n    期望: {expected!r}\n    实际: {output!r}")
    assert not problems, "QA 动态模板翻译不符合预期：\n" + "\n".join(problems)


def test_dynamic_ui_fragments_translate_cleanly() -> None:
    """弹窗/提示动态片段（含全角标点、数字、多行模板）不得残留中文。"""
    rules = load_translation_rules()
    problems: list[str] = []
    for source in DYNAMIC_FRAGMENT_CASES:
        output = translate_string(source, rules)
        if CJK_RE.search(output):
            problems.append(f"  {source!r} -> {output!r}")
    assert not problems, "以下动态片段翻译后仍残留中文：\n" + "\n".join(problems)


def test_template_literals_translate_cleanly_with_placeholder() -> None:
    """index.tsx 的全部中文模板字符串：把 ${...} 替换为数字 3 后必须能翻译干净。"""
    rules = load_translation_rules()
    index = load_index_sources()
    problems = template_literal_translation_problems(index, rules)
    assert not problems, (
        "以下模板字符串在占位符替换后仍残留中文（请补动态正则/短语或词典）：\n"
        + "\n".join(f"  line {line}: {filled!r} -> {output!r}" for line, filled, output in problems)
    )


# ---------------------------------------------------------------------------
# 3) i18n 运行时与语言选择接线
# ---------------------------------------------------------------------------


def _require(source: str, pattern: str, description: str, flags: int = 0) -> None:
    assert re.search(pattern, source, flags), f"缺少 {description}（期望匹配 /{pattern}/）"


def test_i18n_runtime_module_contract() -> None:
    source = _read_text(I18N_TS)
    for name in (
        "getLanguage",
        "hasLanguage",
        "setLanguage",
        "useLanguage",
        "translateString",
        "applyLanguage",
        "startI18nObserver",
        "useI18nRoot",
    ):
        _require(source, rf"export\s+function\s+{name}\b", f"i18n.ts 导出 {name}()")
    _require(source, r'export\s+type\s+Language\s*=\s*"zh"\s*\|\s*"en"', "Language 类型为 zh|en")
    _require(source, r'LANGUAGE_KEY\s*=\s*"freedeckcy\.language"', "localStorage 语言键")
    _require(source, r'localStorage\.(getItem|setItem)\(LANGUAGE_KEY', "localStorage 持久化语言")
    _require(source, r'import\s*\{[^}]*\bEN\b[^}]*\}\s*from\s*"\./i18n\.en"', "i18n.ts 引入 ./i18n.en 的 EN")
    _require(source, r"const\s+exact\s*=\s*EN\[value\]", "translateString() 精确查表 EN[value]")
    _require(source, r"translatePatterns", "translateString() 动态正则兜底")
    _require(source, r"RAW_PHRASE_KEYS", "translateString() 原文全角短语匹配")
    _require(source, r"PHRASE_KEYS", "translateString() 归一化短语兜底")
    _require(source, r"const\s+CJK_ALL\s*=\s*new RegExp\(CJK\.source,\s*\"g\"\)", "CJK 全局计数正则 CJK_ALL")
    _require(source, r"value\.match\(CJK_ALL\)", "countCjk() 必须统计全部 CJK 字符（非仅 1 个）")
    _require(source, r"const\s+normalizedExact\s*=\s*EN\[output\]", "translateString() 归一化后精确查表")
    raw_phrase_at = source.find("replacePhrases(value, RAW_PHRASE_KEYS)")
    pattern_at = source.find("translatePatterns(output)")
    assert raw_phrase_at != -1 and pattern_at != -1 and raw_phrase_at < pattern_at, (
        "translateString() 必须先做原文全角短语匹配，再执行标点归一化的 translatePatterns()"
    )
    _require(source, r"MutationObserver", "i18n DOM MutationObserver")
    _require(source, r"attributeFilter:\s*ATTRIBUTES", "MutationObserver 监听 placeholder/title/aria-label")
    _require(source, r'"placeholder"', "ATTRIBUTES 含 placeholder")
    _require(source, r'"aria-label"', "ATTRIBUTES 含 aria-label")
    _require(source, r'"aria-description"', "ATTRIBUTES 含 aria-description")
    _require(source, r"data-fdc-i18n", "data-fdc-i18n 翻译范围标记")
    _require(source, r"data-fdc-i18n-skip", "data-fdc-i18n-skip 跳过标记")
    _require(source, r"useI18nRoot", "useI18nRoot 根节点挂钩")
    _require(source, r"startI18nObserver", "startI18nObserver 入口")


def test_index_tsx_language_chooser_and_useLanguage_wiring() -> None:
    source = _read_text(INDEX_TSX)
    _require(
        source,
        r'import\s*\{[^}]*\bhasLanguage\b[^}]*\bsetLanguage\b[^}]*\btranslateString\b'
        r'[^}]*\buseI18nRoot\b[^}]*\buseLanguage\b[^}]*\}\s*from\s*"\./i18n"',
        "index.tsx 从 ./i18n 引入语言/翻译 API",
        re.S,
    )
    _require(source, r"function\s+LanguageChooser\s*\(", "LanguageChooser 组件（首次启动语言选择）")
    _require(source, r"function\s+LanguageSection\s*\(", "LanguageSection 组件（设置页语言切换）")
    assert source.count('setLanguage("zh")') >= 2, "语言切换按钮缺少 setLanguage(\"zh\")"
    assert source.count('setLanguage("en")') >= 2, "语言切换按钮缺少 setLanguage(\"en\")"
    _require(source, r"hasLanguage\(\)", "hasLanguage() 首次启动判断")
    _require(source, r"if\s*\(\s*!hasLanguage\(\)\s*\)\s*return\s+SP_JSX\.jsx\(LanguageChooser", "首次启动渲染 LanguageChooser")
    assert source.count("useLanguage()") >= 2, "useLanguage() 调用次数不足（QAM 与设置页都应订阅语言）"
    _require(source, r"SP_JSX\.jsx\(LanguageSection,\s*\{\s*language:\s*language\s*\}\)", "LanguageSection 接收 language 状态")
    _require(source, r'language\s*===\s*"zh"', "语言按钮按当前语言禁用（zh）")
    _require(source, r'language\s*===\s*"en"', "语言按钮按当前语言禁用（en）")
    i18n_root_count = source.count('"data-fdc-i18n"')
    assert i18n_root_count >= 6, (
        f"data-fdc-i18n 根节点只有 {i18n_root_count} 个，新增 UI 根节点需要标记翻译范围"
    )
    assert source.count("useI18nRoot(") >= 5, "useI18nRoot() 挂钩的根节点过少"
    assert source.count("translateString(") >= 40, "translateString() 显式调用过少，检查 i18n 接线是否被移除"
    _require(source, r"next\.title\s*=\s*translateString\(", "toaster.title 翻译")
    _require(source, r"next\.body\s*=\s*translateString\(", "toaster.body 翻译")


# ---------------------------------------------------------------------------
# 3.5) translateString 语言门控（v0.58.28：中文模式弹窗/ toast 不再中英混排）
# ---------------------------------------------------------------------------

I18N_LANGUAGE_HARNESS = REPO_ROOT / "tests" / "ui" / "i18n_language_harness.cjs"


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
    return any((candidate / "lib" / "typescript.js").is_file() or (candidate / "package.json").is_file() for candidate in candidates)


NODE = _find_node()


def test_translate_string_is_language_gated_for_chinese_mode() -> None:
    """translateString() 入口必须先看语言：非英文模式原样返回，英文模式才查词典。

    0.58.27 真机：中文模式下「确认执行备份恢复？」弹窗标题/说明全英文、按钮 继续 + Cancel
    中英混排；根因是 ConfirmModal/showModal 调用点普遍直接调用 translateString(中文)
    （例如 strTitle: translateString("确认执行备份恢复？")），而旧 translateString
    不看 getLanguage() 就查 EN 词典。门控加在 translateString() 入口即可覆盖全部调用点。
    """
    source = _read_text(I18N_TS)
    start = source.find("export function translateString(")
    assert start != -1, "缺少 translateString()"
    end = source.find("\n}\n", start)
    assert end != -1, "translateString() 未正常结束"
    function_body = source[start:end]
    gate = 'if (getLanguage() !== "en")'
    assert gate in function_body, "translateString() 缺少 getLanguage() !== \"en\" 语言门控"
    assert function_body.index(gate) < function_body.index("const exact = EN[value]"), (
        "语言门控必须在查词典（const exact = EN[value]）之前"
    )
    assert re.search(r'if \(getLanguage\(\) !== "en"\)\s*\n\s*return value;', function_body), (
        "中文模式必须原样 return value"
    )
    # 既有英文词典/动态模板兜底不能丢（英文模式行为不变）。
    for marker in ("translatePatterns", "RAW_PHRASE_KEYS", "PHRASE_KEYS"):
        assert marker in function_body, f"translateString() 丢失英文翻译兜底 {marker}"
    # 修改发生在 i18n.ts，而不是逐个调用点加语言判断（调用点仍保持统一写法）。
    index_source = _read_text(INDEX_TSX)
    assert 'strTitle: translateString("确认执行备份恢复？")' in index_source
    assert 'strCancelButtonText: translateString("取消")' in index_source


@pytest.mark.skipif(NODE is None, reason="node executable not available")
@pytest.mark.skipif(not I18N_LANGUAGE_HARNESS.is_file(), reason="tests/ui/i18n_language_harness.cjs missing")
def test_i18n_language_harness() -> None:
    """行为 harness：真实执行 i18n.ts，验证中文保留原样 / 英文照常翻译 / 切回中文恢复。"""
    if not _typescript_available():
        pytest.skip("typescript package not installed (harness transpiles src/i18n.ts)")
    result = subprocess.run(
        [NODE, str(I18N_LANGUAGE_HARNESS)],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=120,
    )
    if result.returncode != 0:
        raise AssertionError(
            "i18n language harness failed\n"
            f"--- stdout ---\n{result.stdout}\n--- stderr ---\n{result.stderr}"
        )
    assert "I18N_LANGUAGE_HARNESS_OK" in result.stdout, result.stdout


# ---------------------------------------------------------------------------
# 4) 当前缺口报告（始终通过，用于在 pytest summary 里提示存量问题）
# ---------------------------------------------------------------------------


def test_report_current_i18n_gaps() -> None:
    """汇总当前覆盖率/缺口，通过 warnings 汇报（不因存量缺口失败）。"""
    dictionaries = load_dictionaries()
    rules = load_translation_rules()
    index = load_index_sources()

    plain_cjk = {literal.text for literal in index.strings if CJK_RE.search(literal.text)}
    plain_gaps = set(untranslated_ui_literals(index, rules))
    explicit_gaps = set(untranslated_explicit_arguments(index, rules))
    total_templates, matched_templates = template_glossary_matches(index)
    malformed = malformed_entries(dictionaries)
    duplicates = duplicate_keys(dictionaries.missing)
    base_by_key = {entry.key: entry for entry in dictionaries.base}
    missing_by_key = {entry.key: entry for entry in dictionaries.missing}

    lines = [
        "FreedeckCY 前端 i18n 覆盖率现状：",
        f"  词典: EN_BASE {len(dictionaries.base)} 条, EN_MISSING {len(dictionaries.missing)} 条, "
        f"合并后 {len(dictionaries.en())} 个唯一 key",
        f"  EN_MISSING 重复 key: {len(duplicates)} 个（存量）",
        f"  跨词典覆盖 key: {len(set(base_by_key) & set(missing_by_key))} 个（存量）",
        f"  畸形词条: {len(malformed)} 条（存量，运行时不会命中）",
        f"  index.tsx 中文普通字符串: {len(plain_cjk)} 个唯一值，"
        f"翻译干净 {len(plain_cjk) - len(plain_gaps)} 个，缺口 {len(plain_gaps)} 个",
        f"  translateString(...) 显式参数缺口: {len(explicit_gaps)} 个",
        f"  模板字符串源码级词表命中: {matched_templates}/{total_templates}",
    ]
    if plain_gaps:
        sample = "、".join(repr(text) for text in sorted(plain_gaps)[:12])
        lines.append(f"  界面字面量缺口示例: {sample}")
    if explicit_gaps:
        lines.append(f"  显式参数缺口: {'、'.join(repr(text) for text in sorted(explicit_gaps))}")
    warnings_message("\n".join(lines))


# 供 pytest 直接执行本文件时（python tests/test_i18n_coverage.py）做一次快速自检。
if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([str(Path(__file__))]))
