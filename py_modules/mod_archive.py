"""mod_archive.py - Mod 压缩包安全检查与安全解压核心（纯 stdlib + 可注入外部命令）。

本模块为「本地游戏 Mod 管理器」提供压缩包入口的安全检查与安全解压。它不依赖
第三方库、不联网、不执行压缩包内任何文件，只做：

- ``detect_format`` / ``is_supported``：按内容魔数（优先）与扩展名判断格式；
- ``inspect_archive``：解压前检查格式、条目路径、符号链接、加密、数量、体积、
  分卷与空包，返回可展示给前端的目录清单；
- ``extract_archive``：zip/tar 用 stdlib 逐条安全解压；7z/rar 通过可注入的
  ``runner(argv, cwd)`` 调用 ``7z x -y -o<dest>``，解压后再次校验实际结果。

安全策略
--------
- 拒绝：绝对路径 / 盘符路径 / ``..`` 越界 / NUL 路径、符号链接、硬链接、
  设备与管道文件、加密包、重复条目、空包、损坏包、条目数或解压后总大小超限、
  分卷命名（``.7z.001`` / ``.part1.rar`` 等，提示先合并分卷）；
- 解压时不信任归档声明的路径：逐条规范化，并用 realpath 校验目标仍位于目标
  目录内，防止目标目录里预埋符号链接导致越界写入；
- 解压后递归复检目标目录：出现符号链接 / 非普通文件 / 实际体积超限立即失败；
- 失败时 best-effort 清理本次写入：目标目录是本次新建的则整体清空，原本就存在
  的则只删除本次创建的条目，绝不删除调用方原有内容。

返回值全部 JSON-safe（仅 str/int/list/dict），可直接由 Decky 暴露给前端。

外部命令注入
------------
7z/rar 需要 7-Zip：``runner(argv, cwd)`` 由调用方注入（默认为 :func:`_default_runner`，
即 ``subprocess.run(argv, cwd=cwd, stdin=DEVNULL, stdout=PIPE, stderr=PIPE)``）。
runner 应返回带 ``returncode`` 的对象（如 ``subprocess.CompletedProcess``），也可
返回 ``None``（视为成功）或整数退出码：:

    extract_archive("mod.7z", "/tmp/out", runner=my_runner)

默认在 PATH 中依次查找 ``7z`` / ``7zz`` / ``7za``；找不到时抛可读
:class:`ArchiveError`。传入自定义 runner 时不会再自行查找二进制（argv[0] 固定为
``"7z"``），便于测试或接入插件内置的 7zz。

已知边界
--------
- zip/tar 在写盘前就能完整完成条目校验；tar 采用流式遍历，条目数超限立即中断，
  不会把 ``getmembers()`` 的完整列表读进内存；zip 复用打开时已有的中央目录列表
  做长度预检，不再构建额外结构。
- 7z/rar 的 ``inspect_archive`` 会用 ``7z l -slt`` 只读列表做同样校验，解析到
  条目上限即停止、stdout 超过 64 MiB 直接拒绝、外部命令 300 秒超时；解压阶段会
  自行再 inspect 一次，并在解压后复检「上级目录新增兄弟项 / 实际文件集与清单
  一致」，因此不会把 7z/rar 的条目信息当作唯一可信输入。
- 本模块只负责“安全地解压到指定目录”，不判断 Mod 内容是否可信、不执行任何包内
  文件；调用方仍需提示用户只安装来源可信的 Mod。
"""

from __future__ import annotations

import io
import logging
import os
import re
import shutil
import stat
import subprocess
import tarfile
import zipfile
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger("freedeckcy.mod_archive")
if not logger.handlers:  # 库代码不配置全局日志，避免污染 Decky 日志
    logger.addHandler(logging.NullHandler())

__all__ = [
    "ArchiveError",
    "SUPPORTED_EXTENSIONS",
    "MAX_FILES",
    "MAX_BYTES",
    "detect_format",
    "is_supported",
    "looks_like_multi_volume",
    "inspect_archive",
    "extract_archive",
]

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

MAX_FILES = 5000
"""单次检查/解压允许的最大文件数。"""

MAX_BYTES = 2 * 1024 ** 3
"""单次检查/解压允许的解压后总字节数（2 GiB）。"""

MAX_TOOL_STDOUT_BYTES = 64 * 1024 * 1024
"""7z/rar 外部命令 stdout 上限（64 MiB）；超过直接拒绝解析，避免大列表耗尽内存。"""

TOOL_TIMEOUT_SECONDS = 300
"""单个 7z/rar 外部命令的超时秒数（超时由 subprocess 终止进程）。"""

SUPPORTED_EXTENSIONS = {".zip", ".7z", ".rar", ".tar", ".tar.gz", ".tgz"}
"""支持的压缩包扩展名（小写，比较时统一转小写）。"""

# 扩展名 -> 格式；顺序必须“长后缀在前”，避免 .tar.gz 被 .tar 截断。
_EXTENSION_FORMATS: Tuple[Tuple[str, str], ...] = (
    (".tar.gz", "tar"),
    (".tgz", "tar"),
    (".zip", "zip"),
    (".7z", "7z"),
    (".rar", "rar"),
    (".tar", "tar"),
)

# 分卷命名：game.7z.001 / game.zip.001 / game.part1.rar / game.z01 / game.r00。
_MULTI_VOLUME_RE = re.compile(
    r"(?:\.(?:7z|zip|rar)\.\d{2,4}"
    r"|\.part\d+\.rar"
    r"|\.z\d{2,}"
    r"|\.r\d{2,})$",
    re.IGNORECASE,
)

# Windows 盘符（C:/、C:\、C:xxx 都算）。
_DRIVE_RE = re.compile(r"^[A-Za-z]:")

_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")

_SEVEN_ZIP_NAMES: Tuple[str, ...] = ("7z", "7zz", "7za")

_CHUNK_SIZE = 1024 * 1024
_HEAD_SIZE = 560  # tar 的 ustar 魔数在偏移 257 处，读 560 字节足够。

_ZIP_MAGICS: Tuple[bytes, ...] = (b"PK\x03\x04", b"PK\x05\x06", b"PK\x07\x08")
_SEVEN_ZIP_MAGIC = b"7z\xbc\xaf\x27\x1c"
_RAR_MAGIC = b"Rar!\x1a\x07"
_GZIP_MAGIC = b"\x1f\x8b"


class ArchiveError(ValueError):
    """压缩包不存在、损坏、不安全或解压失败（信息可读，可直接展示给用户）。"""


# ---------------------------------------------------------------------------
# 小工具：路径 / 展示文本 / 大小 / 上限
# ---------------------------------------------------------------------------


def _coerce_path(value: Any, label: str = "路径") -> str:
    """把 str / os.PathLike 统一成非空 str；其它类型抛 ValueError。"""
    if isinstance(value, os.PathLike):
        try:
            value = os.fspath(value)
        except TypeError as exc:  # pragma: no cover - 极端平台
            raise ValueError(f"{label}必须是字符串或 pathlib.Path") from exc
    if not isinstance(value, str):
        raise ValueError(f"{label}必须是字符串或 pathlib.Path")
    if not value:
        raise ValueError(f"{label}不能为空")
    return value


def _display(value: Any, limit: int = 200) -> str:
    """清理控制字符并截断的展示文本（返回给前端 / 异常信息用）。"""
    if isinstance(value, bytes):
        text = value.decode("utf-8", "replace")
    elif value is None:
        text = ""
    else:
        text = str(value)
    text = _CONTROL_RE.sub(" ", text).strip()
    if len(text) > limit:
        text = text[:limit] + "..."
    return text


def _format_size(num: Any) -> str:
    """把字节数格式化成人类可读文本（仅用于错误信息）。"""
    try:
        value = int(num)
    except (TypeError, ValueError):
        return _display(num)
    if value >= 1024 ** 3:
        return f"{value / 1024 ** 3:.1f} GiB"
    if value >= 1024 ** 2:
        return f"{value / 1024 ** 2:.1f} MiB"
    if value >= 1024:
        return f"{value / 1024:.1f} KiB"
    return f"{value} B"


def _normalize_limits(max_files: Any, max_bytes: Any) -> Tuple[int, int]:
    """校验并归一化 max_files / max_bytes（必须是正整数）。"""
    try:
        file_limit = int(max_files)
        byte_limit = int(max_bytes)
    except (TypeError, ValueError) as exc:
        raise ValueError("max_files / max_bytes 必须是整数") from exc
    if file_limit <= 0 or byte_limit <= 0:
        raise ValueError("max_files / max_bytes 必须为正数")
    return file_limit, byte_limit


def _check_entry_limits(count: int, total: int, file_limit: int, byte_limit: int) -> None:
    """条目数 / 声明体积超限时抛可读 ArchiveError。"""
    if count > file_limit:
        raise ArchiveError(f"压缩包文件数超过上限（{file_limit}）")
    if total > byte_limit:
        raise ArchiveError(f"压缩包解压后总大小超过上限（{_format_size(byte_limit)}）")


def _format_from_extension(value: Any) -> Optional[str]:
    """按扩展名判断格式；不支持返回 None（不访问文件系统）。"""
    try:
        text = _coerce_path(value, "压缩包路径")
    except ValueError:
        return None
    lowered = os.path.basename(text.replace("\\", "/")).lower()
    for suffix, archive_format in _EXTENSION_FORMATS:
        if lowered.endswith(suffix):
            return archive_format
    return None


def _require_archive_file(path: Any) -> str:
    """校验压缩包路径并返回绝对路径；不存在 / 非普通文件 / 符号链接抛错。"""
    text = _coerce_path(path, "压缩包路径")
    absolute = os.path.abspath(os.path.expanduser(text))
    if os.path.islink(absolute):
        raise ArchiveError(f"压缩包路径不能是符号链接: {_display(text)}")
    if not os.path.exists(absolute):
        raise ArchiveError(f"压缩包不存在: {_display(text)}")
    if not os.path.isfile(absolute):
        raise ArchiveError(f"压缩包不是普通文件: {_display(text)}")
    return absolute


def _prepare_dest_dir(dest_dir: Any) -> Tuple[str, bool]:
    """校验并创建目标目录，返回 ``(绝对路径, 调用前是否已存在)``。"""
    text = _coerce_path(dest_dir, "目标目录")
    absolute = os.path.abspath(os.path.expanduser(text))
    if os.path.islink(absolute):
        raise ArchiveError(f"目标目录不能是符号链接: {_display(text)}")
    existed = os.path.exists(absolute)
    if existed:
        if not os.path.isdir(absolute):
            raise ArchiveError(f"目标路径已存在且不是目录: {_display(text)}")
    else:
        try:
            os.makedirs(absolute, exist_ok=True)
        except OSError as exc:
            raise ArchiveError(
                f"无法创建目标目录: {_display(text)}（{_display(exc)}）"
            ) from exc
    if not os.access(absolute, os.W_OK | os.X_OK):
        raise ArchiveError(f"目标目录不可写: {_display(text)}")
    return absolute, existed


# ---------------------------------------------------------------------------
# 格式识别 / 分卷识别
# ---------------------------------------------------------------------------


def _read_head(path: str) -> bytes:
    try:
        with open(path, "rb") as handle:
            return handle.read(_HEAD_SIZE)
    except OSError:  # pragma: no cover - 调用前已确认可读
        return b""


def detect_format(path: Any) -> Optional[str]:
    """识别压缩包格式，返回 ``"zip"`` / ``"tar"`` / ``"7z"`` / ``"rar"``。

    优先读取内容魔数（所以改了扩展名也能识别），无法识别时再按扩展名兜底
    （用于损坏 / 加密 / 空文件仍能给出更准确的错误）。路径不存在、不是普通
    文件或是符号链接时返回 ``None``，不会抛异常、不会解压。
    """
    try:
        text = _coerce_path(path, "压缩包路径")
    except ValueError:
        return None
    absolute = os.path.abspath(os.path.expanduser(text))
    if os.path.islink(absolute) or not os.path.isfile(absolute):
        return None
    head = _read_head(absolute)
    if head.startswith(_ZIP_MAGICS):
        return "zip"
    if head.startswith(_SEVEN_ZIP_MAGIC):
        return "7z"
    if head.startswith(_RAR_MAGIC):
        return "rar"
    if head.startswith(_GZIP_MAGIC):
        # 只支持 gzip 包裹的 tar（.tar.gz / .tgz），不支持裸 .gz。
        return "tar"
    if len(head) >= 262 and head[257:262] == b"ustar":
        return "tar"
    return _format_from_extension(absolute)


def is_supported(path: Any) -> bool:
    """按扩展名判断是否为支持的压缩包（大小写不敏感，只看名字不读文件）。"""
    return _format_from_extension(path) is not None


def looks_like_multi_volume(path: Any) -> bool:
    """按文件名判断是否像分卷压缩包（``.7z.001`` / ``.part1.rar`` / ``.r00`` 等）。"""
    try:
        text = _coerce_path(path, "压缩包路径")
    except ValueError:
        return False
    name = os.path.basename(text.replace("\\", "/"))
    return bool(_MULTI_VOLUME_RE.search(name))


def _reject_multi_volume(archive_path: str) -> None:
    if looks_like_multi_volume(archive_path):
        name = os.path.basename(archive_path)
        raise ArchiveError(
            f"检测到分卷压缩包，暂不支持直接处理: {_display(name)}；"
            "请先合并分卷或解压后再导入"
        )


# ---------------------------------------------------------------------------
# 条目路径规范化
# ---------------------------------------------------------------------------


def _normalize_entry_name(raw: Any, *, is_dir: bool = False) -> str:
    """校验并规范化压缩包条目名（统一 ``/``）。

    拒绝：非字符串、NUL、绝对路径、Windows 盘符、``..`` 越界；空段与 ``.``
    段直接丢弃，``dir/`` 与 ``./dir`` 都规范化成 ``dir``。根目录条目（``./``）
    对文件没有意义，返回空串由调用方忽略；非目录条目为空则视为非法。
    """
    if not isinstance(raw, str):
        raise ArchiveError(f"压缩包条目路径类型异常，已拒绝: {_display(raw)}")
    if "\x00" in raw:
        raise ArchiveError("压缩包条目路径包含 NUL 字符，已拒绝")
    text = raw.replace("\\", "/")
    if text.startswith("/"):
        raise ArchiveError(f"压缩包包含绝对路径条目，已拒绝: {_display(raw)}")
    if _DRIVE_RE.match(text):
        raise ArchiveError(f"压缩包包含盘符路径条目，已拒绝: {_display(raw)}")
    parts = text.split("/")
    if ".." in parts:
        raise ArchiveError(f"压缩包包含路径穿越（..）条目，已拒绝: {_display(raw)}")
    cleaned = [part for part in parts if part not in ("", ".")]
    if not cleaned:
        if is_dir:
            return ""
        raise ArchiveError(f"压缩包包含非法条目路径，已拒绝: {_display(raw)}")
    return "/".join(cleaned)


def _root_prefix(names: Sequence[str]) -> str:
    """所有文件都位于同一个顶层目录时返回该目录名，否则返回空串。"""
    if not names:
        return ""
    first_segment = ""
    for name in names:
        if "/" not in name:
            return ""
        head = name.split("/", 1)[0]
        if not first_segment:
            first_segment = head
        elif head != first_segment:
            return ""
    return first_segment


# macOS 资源分支目录 / 元数据文件：与 mod_loader 的安装过滤保持一致，
# 解压时直接跳过，避免把 __MACOSX/._xxx 和 .DS_Store 当成 Mod 内容。
_IGNORED_DIR_NAMES = frozenset({"__MACOSX"})
_IGNORED_FILE_NAMES = frozenset({".DS_Store"})


def _is_ignored_entry(name: str) -> bool:
    """判断规范化后的条目路径是否属于应忽略的系统垃圾条目。"""
    if not name:
        return False
    parts = name.split("/")
    if any(part in _IGNORED_DIR_NAMES for part in parts):
        return True
    return parts[-1] in _IGNORED_FILE_NAMES


# ---------------------------------------------------------------------------
# zip：安全检查
# ---------------------------------------------------------------------------


def _zip_plan(
    archive: zipfile.ZipFile,
    file_limit: int,
    byte_limit: int,
) -> Tuple[List[Tuple[str, int, zipfile.ZipInfo]], List[str]]:
    """读取 zip 目录并做完整安全检查，返回 ``[(name, size, ZipInfo)]``。

    ``zipfile`` 在打开时已经构建了中央目录列表（``archive.filelist``），这里直接
    复用同一份列表做长度预检，不再额外调用 ``infolist()`` 构造新结构；总条目数
    （含目录 / 垃圾条目）超过上限时在逐条校验前就拒绝，避免为超限包做无谓解析。
    """
    plan: List[Tuple[str, int, zipfile.ZipInfo]] = []
    warnings: List[str] = []
    seen: set = set()
    total = 0
    backslash_warned = False

    entries = getattr(archive, "filelist", None)
    if not isinstance(entries, list):  # pragma: no cover - 标准库始终提供
        entries = archive.infolist()
    if len(entries) > file_limit:
        raise ArchiveError(f"压缩包文件数超过上限（{file_limit}）")

    for info in entries:
        raw_name = info.filename
        display = _display(raw_name)
        if int(info.flag_bits or 0) & 0x1:
            raise ArchiveError(f"不支持加密压缩包（含加密条目），已拒绝: {display}")
        mode = (int(info.external_attr or 0) >> 16) & 0xFFFF
        is_link = stat.S_ISLNK(mode)
        is_dir = bool(info.is_dir()) or stat.S_ISDIR(mode)
        if is_link:
            raise ArchiveError(f"压缩包包含符号链接条目，已拒绝: {display}")
        if "\\" in raw_name and not backslash_warned:
            warnings.append("压缩包内部分路径使用反斜杠，已按 POSIX 规则规范化")
            backslash_warned = True
        name = _normalize_entry_name(raw_name, is_dir=is_dir)
        if not name:
            continue
        try:
            size = max(0, int(info.file_size or 0))
        except (TypeError, ValueError):
            size = 0
        if is_dir:
            continue
        if _is_ignored_entry(name):
            # 垃圾条目解压时被跳过，但声明体积仍计入预算，防止用 __MACOSX
            # 之类条目绕过字节上限（7z/rar 场景更关键）。
            total += size
            if total > byte_limit:
                raise ArchiveError(
                    f"压缩包解压后总大小超过上限（{_format_size(byte_limit)}）"
                )
            continue
        if name in seen:
            raise ArchiveError(f"压缩包包含重复条目，已拒绝: {_display(name)}")
        seen.add(name)
        plan.append((name, size, info))
        total += size
        _check_entry_limits(len(plan), total, file_limit, byte_limit)

    if not plan:
        raise ArchiveError("压缩包为空（不包含任何文件）")
    plan.sort(key=lambda item: item[0])
    return plan, warnings


def _open_zip(archive_path: str) -> zipfile.ZipFile:
    try:
        return zipfile.ZipFile(archive_path)
    except ArchiveError:
        raise
    except (zipfile.BadZipFile, OSError, EOFError, ValueError) as exc:
        raise ArchiveError(f"压缩包无效或已损坏（zip）：{_display(exc)}") from exc


# ---------------------------------------------------------------------------
# tar：安全检查
# ---------------------------------------------------------------------------


def _tar_plan(
    archive: tarfile.TarFile,
    file_limit: int,
    byte_limit: int,
) -> List[Tuple[str, int, tarfile.TarInfo]]:
    """流式遍历 tar 成员并校验，返回 ``[(name, size, TarInfo)]``（只保留普通文件）。

    不在内存里构建 ``getmembers()`` 的完整列表：``for member in archive`` 逐条读取，
    条目数（含目录条目）一旦超过 ``file_limit`` 立即中断并抛错，声明体积累计超过
    ``byte_limit`` 也立即中断，避免恶意 tar 用海量条目/超大声明体积拖垮进程。
    """
    plan: List[Tuple[str, int, tarfile.TarInfo]] = []
    seen: set = set()
    total = 0
    scanned = 0

    try:
        for member in archive:
            scanned += 1
            if scanned > file_limit:
                raise ArchiveError(f"压缩包文件数超过上限（{file_limit}）")
            display = _display(member.name)
            if member.issym() or member.islnk():
                raise ArchiveError(f"压缩包包含链接条目，已拒绝: {display}")
            is_dir = member.isdir()
            if not is_dir and not member.isreg():
                raise ArchiveError(
                    f"压缩包包含不支持的条目类型（设备/管道等），已拒绝: {display}"
                )
            name = _normalize_entry_name(member.name, is_dir=is_dir)
            if not name:
                continue
            try:
                size = max(0, int(member.size or 0))
            except (TypeError, ValueError):
                size = 0
            if is_dir:
                continue
            if _is_ignored_entry(name):
                total += size
                if total > byte_limit:
                    raise ArchiveError(
                        f"压缩包解压后总大小超过上限（{_format_size(byte_limit)}）"
                    )
                continue
            if name in seen:
                raise ArchiveError(f"压缩包包含重复条目，已拒绝: {_display(name)}")
            seen.add(name)
            plan.append((name, size, member))
            total += size
            _check_entry_limits(len(plan), total, file_limit, byte_limit)
    except ArchiveError:
        raise
    except Exception as exc:  # 损坏的 gzip/bz2/xz / 截断的 tar 可能抛各种异常
        raise ArchiveError(f"压缩包无效或已损坏（tar）：{_display(exc)}") from exc

    if not plan:
        raise ArchiveError("压缩包为空（不包含任何文件）")
    plan.sort(key=lambda item: item[0])
    return plan


def _open_tar(archive_path: str) -> tarfile.TarFile:
    try:
        return tarfile.open(archive_path, "r:*")
    except ArchiveError:
        raise
    except Exception as exc:
        raise ArchiveError(f"压缩包无效或已损坏（tar）：{_display(exc)}") from exc


# ---------------------------------------------------------------------------
# 7z / rar：外部工具调用
# ---------------------------------------------------------------------------


def _find_seven_zip() -> str:
    """在 PATH 中查找 7-Zip 可执行文件；找不到返回空串。"""
    for name in _SEVEN_ZIP_NAMES:
        found = shutil.which(name)
        if found:
            return found
    return ""


def _resolve_seven_zip(runner: Any, action: str) -> str:
    """返回要写入 argv[0] 的 7z 路径；找不到且没有注入 runner 时抛可读错误。"""
    if runner is not None:
        # 自定义 runner 自行负责执行环境（测试桩 / 插件内置 7zz），这里固定用 "7z"。
        return "7z"
    found = _find_seven_zip()
    if not found:
        raise ArchiveError(
            f"未找到 7z 命令，无法{action} 7z/rar 压缩包；"
            "请安装 7-Zip（7z/7zz/7za）、改用 zip/tar，或通过 runner 注入解压命令"
        )
    return found


def _default_runner(argv: List[str], cwd: Optional[str] = None):
    """默认外部命令执行器：stdout/stderr 捕获，stdin 置空避免密码交互挂起。

    统一加 ``timeout=TOOL_TIMEOUT_SECONDS``：超时由 ``subprocess.run`` 终止子进程，
    避免损坏/恶意压缩包让 7z 卡死；部分平台的子进程可能仍被 7z 派生，属于已知边界。
    """
    return subprocess.run(
        argv,
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=TOOL_TIMEOUT_SECONDS,
    )


def _to_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _coerce_runner_result(result: Any) -> Tuple[int, str, str]:
    """把 runner 返回值归一化成 ``(returncode, stdout, stderr)``。"""
    if result is None:
        return 0, "", ""
    if isinstance(result, bool):  # bool 是 int 子类，先处理
        return (0 if result else 1), "", ""
    if isinstance(result, int):
        return result, "", ""
    if isinstance(result, (tuple, list)):
        code: Any = result[0] if result else 0
        try:
            returncode = int(code)
        except (TypeError, ValueError):
            returncode = 0
        stdout = _to_text(result[1]) if len(result) > 1 else ""
        stderr = _to_text(result[2]) if len(result) > 2 else ""
        return returncode, stdout, stderr
    returncode = getattr(result, "returncode", None)
    if returncode is not None:
        try:
            code_int = int(returncode)
        except (TypeError, ValueError):
            code_int = 0 if not returncode else 1
        return (
            code_int,
            _to_text(getattr(result, "stdout", "")),
            _to_text(getattr(result, "stderr", "")),
        )
    # 无法识别的返回值按成功处理，避免第三方 runner 返回自定义对象时误报。
    return 0, "", ""


def _diagnostic(value: Any) -> str:
    """从 7z 输出里提取一行可读诊断信息（优先最后几行）。"""
    text = _to_text(value).strip()
    if not text:
        return ""
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    return _display(" | ".join(lines[-3:]), 300)


def _run_tool(
    runner: Any,
    argv: List[str],
    cwd: Optional[str],
    action: str,
) -> Tuple[str, str]:
    """执行外部命令并检查退出码；返回 ``(stdout, stderr)`` 文本。"""
    execute = runner if runner is not None else _default_runner
    try:
        result = execute(argv, cwd)
    except ArchiveError:
        raise
    except subprocess.TimeoutExpired as exc:
        raise ArchiveError(
            f"{action}超时（超过 {TOOL_TIMEOUT_SECONDS} 秒），已终止 7z 进程"
        ) from exc
    except FileNotFoundError as exc:
        raise ArchiveError(
            f"未找到 7z 命令，无法{action}：{_display(exc)}；"
            "请安装 7-Zip 或改用 zip/tar"
        ) from exc
    except OSError as exc:
        raise ArchiveError(f"无法执行 7z 完成{action}：{_display(exc)}") from exc
    except Exception as exc:  # 第三方 runner / 子进程异常统一转成可读错误
        raise ArchiveError(f"{action}时 7z 执行失败：{_display(exc)}") from exc

    # 先按原始 bytes 长度做上限预检，避免把超大输出完整解码进内存后才拒绝。
    raw_stdout = getattr(result, "stdout", None)
    if isinstance(raw_stdout, (bytes, bytearray)) and len(raw_stdout) > MAX_TOOL_STDOUT_BYTES:
        raise ArchiveError(
            f"7z/rar 输出超过上限（{_format_size(MAX_TOOL_STDOUT_BYTES)}），已拒绝解析"
        )

    returncode, stdout, stderr = _coerce_runner_result(result)
    if len(stdout) > MAX_TOOL_STDOUT_BYTES or len(stderr) > MAX_TOOL_STDOUT_BYTES:
        raise ArchiveError(
            f"7z/rar 输出超过上限（{_format_size(MAX_TOOL_STDOUT_BYTES)}），已拒绝解析"
        )
    if returncode != 0:
        hint = _diagnostic(stderr) or _diagnostic(stdout) or "无输出"
        raise ArchiveError(f"{action}失败（7z 退出码 {returncode}）：{hint}")
    return stdout, stderr


def _parse_7z_listing(
    text: str, max_items: Optional[int] = None
) -> Tuple[bool, List[Dict[str, Any]]]:
    """解析 ``7z l -slt`` 输出，返回 ``(是否找到条目分隔符, 原始条目列表)``。

    条目字段：``Path`` / ``Size`` / ``Attributes`` / ``Encrypted`` /
    ``Symbolic Link`` / ``Hard Link`` / ``Folder``；解析失败不抛错，由调用方
    根据 ``has_separator`` 判断输出是否可解析。

    ``max_items`` 非 None 时，解析到足够条目后立即停止（用于在恶意超大目录
    列表上提前中断，避免把整段 stdout 完全解析成 Python 结构）。
    """
    items: List[Dict[str, Any]] = []
    section: Dict[str, str] = {}
    has_separator = False

    def _flush() -> bool:
        if not section:
            return False
        path = section.get("Path", "").strip()
        if path:
            items.append(dict(section))
            if max_items is not None and len(items) >= max_items:
                return True
        return False

    for raw_line in io.StringIO(text):
        line = raw_line.rstrip()
        if line.startswith("----------"):
            has_separator = True
            continue
        if not has_separator:
            continue
        if not line.strip():
            if _flush():
                return has_separator, items
            section = {}
            continue
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if key:
            section[key] = value.strip()
    _flush()
    return has_separator, items


def _seven_zip_entry_flags(section: Dict[str, str]) -> Tuple[bool, bool, bool]:
    """从 -slt 条目字段里解析 ``(is_dir, is_link, encrypted)``。"""
    attributes = str(section.get("Attributes", "")).upper()
    flags = attributes.split(" ", 1)[0]
    is_dir = "D" in flags or str(section.get("Folder", "")).strip() == "+"
    is_link = (
        bool(section.get("Symbolic Link"))
        or "Symbolic Link" in section
        or "Hard Link" in section
        or flags.startswith("L")
    )
    encrypted = str(section.get("Encrypted", "")).strip() == "+"
    return is_dir, is_link, encrypted


def _inspect_external_entries(
    archive_path: str,
    archive_format: str,
    file_limit: int,
    byte_limit: int,
    runner: Any,
) -> Tuple[List[Dict[str, Any]], List[str]]:
    """通过 ``7z l -slt`` 只读列表检查 7z/rar 压缩包。

    条目数（含目录条目）超过 ``file_limit`` 时直接拒绝；解析阶段一旦累计到
    ``file_limit + 1`` 个条目就停止，避免为恶意超大列表构建完整结构。
    """
    executable = _resolve_seven_zip(runner, "检查")
    argv = [executable, "l", "-slt", archive_path]
    cwd = os.path.dirname(archive_path) or "."
    stdout, _stderr = _run_tool(runner, argv, cwd, "读取 7z/rar 压缩包目录")

    has_separator, raw_items = _parse_7z_listing(
        stdout, max_items=file_limit + 1
    )
    if not has_separator:
        raise ArchiveError("7z 未返回可解析的条目列表，无法检查该压缩包")
    # 目录条目同样消耗条目预算：它们在解压时也会被创建，不能只统计文件。
    if len(raw_items) > file_limit:
        raise ArchiveError(f"压缩包文件数超过上限（{file_limit}）")

    entries: List[Dict[str, Any]] = []
    seen: set = set()
    total = 0
    for section in raw_items:
        raw_name = str(section.get("Path", ""))
        display = _display(raw_name)
        is_dir, is_link, encrypted = _seven_zip_entry_flags(section)
        if encrypted:
            raise ArchiveError(f"不支持加密压缩包（含加密条目），已拒绝: {display}")
        if is_link:
            raise ArchiveError(f"压缩包包含符号链接条目，已拒绝: {display}")
        name = _normalize_entry_name(raw_name, is_dir=is_dir)
        if not name:
            continue
        try:
            size = max(0, int(str(section.get("Size", "") or 0)))
        except (TypeError, ValueError):
            size = 0
        if is_dir:
            continue
        if _is_ignored_entry(name):
            total += size
            if total > byte_limit:
                raise ArchiveError(
                    f"压缩包解压后总大小超过上限（{_format_size(byte_limit)}）"
                )
            continue
        if name in seen:
            raise ArchiveError(f"压缩包包含重复条目，已拒绝: {_display(name)}")
        seen.add(name)
        entries.append({"name": name, "size": size})
        total += size
        _check_entry_limits(len(entries), total, file_limit, byte_limit)

    if not entries:
        raise ArchiveError("压缩包为空（不包含任何文件）")
    entries.sort(key=lambda item: item["name"])
    return entries, []


# ---------------------------------------------------------------------------
# 解压：目标路径与清理
# ---------------------------------------------------------------------------


def _safe_target_path(dest_real: str, relative_name: str) -> str:
    """返回目标目录内的安全写入路径；越界 / 被符号链接占用时抛 ArchiveError。"""
    candidate = os.path.join(dest_real, *relative_name.split("/"))
    if os.path.islink(candidate):
        raise ArchiveError(f"解压目标路径被符号链接占用，已拒绝: {_display(relative_name)}")
    parent_real = os.path.realpath(os.path.dirname(candidate))
    try:
        inside = os.path.commonpath([dest_real, parent_real]) == dest_real
    except ValueError:  # 不同盘符等
        inside = False
    if not inside:
        raise ArchiveError(f"解压目标路径越界，已拒绝: {_display(relative_name)}")
    return candidate


def _ensure_parent_dir(target_path: str, dest_real: str, created: List[str]) -> None:
    """按需创建目标文件的父目录，并把新建目录记入 created 供失败清理。"""
    parent = os.path.dirname(target_path)
    if parent == dest_real:
        return
    missing: List[str] = []
    current = parent
    while current and current != dest_real and not os.path.exists(current):
        missing.append(current)
        current = os.path.dirname(current)
    for directory in reversed(missing):
        try:
            os.makedirs(directory, exist_ok=True)
        except OSError as exc:
            raise ArchiveError(
                f"无法创建解压目录: {_display(directory)}（{_display(exc)}）"
            ) from exc
        created.append(directory)


def _zip_file_mode(info: zipfile.ZipInfo) -> int:
    mode = (int(info.external_attr or 0) >> 16) & 0xFFFF
    if not mode:
        return 0o644
    return stat.S_IMODE(mode) & 0o777 or 0o644


def _tar_file_mode(member: tarfile.TarInfo) -> int:
    try:
        mode = stat.S_IMODE(int(member.mode or 0o644)) & 0o777
    except (TypeError, ValueError):
        mode = 0o644
    return mode or 0o644


def _write_chunks(source, target_path: str, byte_limit: int, written: int) -> int:
    """把文件对象分块写入目标文件，超限抛 ArchiveError；返回累计写入字节。"""
    with open(target_path, "wb") as output:
        while True:
            chunk = source.read(_CHUNK_SIZE)
            if not chunk:
                break
            output.write(chunk)
            written += len(chunk)
            if written > byte_limit:
                raise ArchiveError(
                    f"压缩包解压后总大小超过上限（{_format_size(byte_limit)}）"
                )
    return written


def _cleanup_after_failure(
    dest_abs: str,
    existed_before: bool,
    top_before: set,
    created: Sequence[str],
    *,
    parent_dir: str = "",
    parent_before: Optional[set] = None,
) -> None:
    """解压失败后 best-effort 清理本次写入的内容（绝不删除调用方原有内容）。"""
    try:
        if os.path.isdir(dest_abs):
            if not existed_before:
                # 目标目录是本次创建的：整体清空，但保留空目录，方便调用方重试。
                shutil.rmtree(dest_abs, ignore_errors=True)
                try:
                    os.makedirs(dest_abs, exist_ok=True)
                except OSError:
                    pass
            else:
                for path in sorted(
                    created, key=lambda item: item.count(os.sep), reverse=True
                ):
                    try:
                        if os.path.islink(path) or os.path.isfile(path):
                            os.unlink(path)
                        elif os.path.isdir(path):
                            try:
                                os.rmdir(path)
                            except OSError:
                                pass
                    except OSError:
                        pass
                if not created:
                    # 外部工具（7z/rar）无法逐条记录：只清本次新增的顶层条目。
                    try:
                        names = os.listdir(dest_abs)
                    except OSError:
                        names = []
                    for name in names:
                        if name in top_before:
                            continue
                        full_path = os.path.join(dest_abs, name)
                        try:
                            if os.path.isdir(full_path) and not os.path.islink(
                                full_path
                            ):
                                shutil.rmtree(full_path, ignore_errors=True)
                            else:
                                os.unlink(full_path)
                        except OSError:
                            pass
        # 7z/rar 可能把条目写到目标目录的上级（.. 越界）：清掉本次新增的兄弟项。
        if parent_dir and parent_before is not None:
            try:
                sibling_names = set(os.listdir(parent_dir))
            except OSError:
                sibling_names = set()
            for name in sibling_names - set(parent_before):
                full_path = os.path.join(parent_dir, name)
                if os.path.abspath(full_path) == os.path.abspath(dest_abs):
                    continue
                try:
                    if os.path.isdir(full_path) and not os.path.islink(full_path):
                        shutil.rmtree(full_path, ignore_errors=True)
                    else:
                        os.unlink(full_path)
                except OSError:
                    pass
    except Exception:  # pragma: no cover - 清理失败不掩盖原始异常
        logger.debug("清理解压残留失败", exc_info=True)


def _extract_zip(
    archive_path: str,
    dest_abs: str,
    file_limit: int,
    byte_limit: int,
    created: List[str],
) -> None:
    """stdlib 安全解压 zip：先完整校验，再逐条写出。"""
    archive = _open_zip(archive_path)
    with archive:
        plan, _warnings = _zip_plan(archive, file_limit, byte_limit)
        dest_real = os.path.realpath(dest_abs)
        written = 0
        for name, _size, info in plan:
            target = _safe_target_path(dest_real, name)
            _ensure_parent_dir(target, dest_real, created)
            # 只记录本次新建的文件用于失败清理；覆盖目标目录原有文件时不记录，
            # 避免清理阶段误删调用方原有内容（best effort 的取舍）。
            if not os.path.lexists(target):
                created.append(target)
            try:
                with archive.open(info) as source:
                    written = _write_chunks(source, target, byte_limit, written)
            except ArchiveError:
                raise
            except Exception as exc:
                raise ArchiveError(
                    f"解压 zip 条目失败: {_display(name)}（{_display(exc)}）"
                ) from exc
            try:
                os.chmod(target, _zip_file_mode(info))
            except OSError:
                pass


def _extract_tar(
    archive_path: str,
    dest_abs: str,
    file_limit: int,
    byte_limit: int,
    created: List[str],
) -> None:
    """stdlib 安全解压 tar 系归档：先流式完整校验，再逐条写出。"""
    archive = _open_tar(archive_path)
    with archive:
        plan = _tar_plan(archive, file_limit, byte_limit)
        dest_real = os.path.realpath(dest_abs)
        written = 0
        for name, _size, member in plan:
            target = _safe_target_path(dest_real, name)
            _ensure_parent_dir(target, dest_real, created)
            # 同 zip：只记录本次新建的文件用于失败清理。
            if not os.path.lexists(target):
                created.append(target)
            try:
                source = archive.extractfile(member)
                if source is None:
                    raise ArchiveError(f"无法读取 tar 条目: {_display(name)}")
                with source:
                    written = _write_chunks(source, target, byte_limit, written)
            except ArchiveError:
                raise
            except Exception as exc:
                raise ArchiveError(
                    f"解压 tar 条目失败: {_display(name)}（{_display(exc)}）"
                ) from exc
            try:
                os.chmod(target, _tar_file_mode(member))
            except OSError:
                pass


def _extract_external(
    archive_path: str,
    dest_abs: str,
    executable: str,
    runner: Any,
) -> None:
    """通过注入的 runner 调用 ``7z x -y -o<dest>`` 解压 7z/rar。"""
    argv = [executable, "x", "-y", f"-o{dest_abs}", archive_path]
    # cwd 指向目标目录：既符合 7z 的用法，也让测试桩能直接往 cwd 里造文件。
    _run_tool(runner, argv, dest_abs, "解压 7z/rar 压缩包")


def _list_dir_names(path: str) -> set:
    """列出一级目录条目名；目录不存在 / 不可读时返回空集合（不抛异常）。"""
    try:
        return set(os.listdir(path))
    except OSError:
        return set()


def _relative_regular_files(root: str) -> set:
    """轻量收集目录内所有普通文件（相对 POSIX 路径）；用于前后快照对比。"""
    found: set = set()
    try:
        walker = os.walk(root, followlinks=False)
        for dirpath, _dirnames, filenames in walker:
            for filename in filenames:
                full_path = os.path.join(dirpath, filename)
                try:
                    if os.path.islink(full_path) or not os.path.isfile(full_path):
                        continue
                except OSError:
                    continue
                relative = os.path.relpath(full_path, root).replace(os.sep, "/")
                found.add(relative)
    except OSError:
        return found
    return found


def _remove_ignored_entries(dest_abs: str) -> None:
    """删除 7z/rar 解压结果里的 macOS 垃圾条目（zip/tar 在计划阶段已跳过）。"""
    try:
        for dirpath, dirnames, filenames in os.walk(
            dest_abs, topdown=True, followlinks=False
        ):
            for dirname in list(dirnames):
                full_path = os.path.join(dirpath, dirname)
                if dirname in _IGNORED_DIR_NAMES and not os.path.islink(full_path):
                    dirnames.remove(dirname)
                    shutil.rmtree(full_path, ignore_errors=True)
            for filename in filenames:
                if filename not in _IGNORED_FILE_NAMES:
                    continue
                full_path = os.path.join(dirpath, filename)
                try:
                    os.unlink(full_path)
                except OSError:
                    pass
    except OSError:  # pragma: no cover - 目标目录刚创建，极端权限问题
        pass


def _summarize_names(names: Sequence[str], limit: int = 3) -> str:
    """展示前几个条目名（异常信息用，避免超长）。"""
    shown = [_display(name, 120) for name in list(names)[:limit]]
    suffix = " 等" if len(names) > limit else ""
    return "、".join(shown) + suffix


def _verify_external_result(
    dest_abs: str,
    expected_names: Sequence[str],
    dest_files_before: set,
    parent_dir: str,
    parent_before: set,
) -> None:
    """7z/rar 解压纵深复检：越界兄弟项 + 实际文件集与 inspect 清单一致。

    目录条目 / 条目顺序允许不同（只比较普通文件集合）；解压前已存在的文件不
    参与“多出条目”判定，避免调用方复用非空目标目录时误报。
    """
    new_siblings = _list_dir_names(parent_dir) - set(parent_before)
    # dest 自身是解压前创建/记录过的，不应算成越界兄弟项。
    new_siblings.discard(os.path.basename(dest_abs))
    if new_siblings:
        raise ArchiveError(
            "解压结果越界写到目标目录的父目录/上级目录，已拒绝: "
            + _summarize_names(sorted(new_siblings))
        )

    expected = {str(name) for name in expected_names if str(name)}
    actual = _relative_regular_files(dest_abs)
    unexpected = sorted(actual - expected - set(dest_files_before))
    missing = sorted(expected - actual)
    if unexpected:
        raise ArchiveError(
            "解压结果与压缩包清单不一致（存在清单之外的条目），已拒绝: "
            + _summarize_names(unexpected)
        )
    if missing:
        raise ArchiveError(
            "解压结果与压缩包清单不一致（缺少清单中的条目），已拒绝: "
            + _summarize_names(missing)
        )


# ---------------------------------------------------------------------------
# 解压结果复检
# ---------------------------------------------------------------------------


def _scan_extracted(
    dest_abs: str,
    file_limit: int,
    byte_limit: int,
) -> Tuple[List[str], int]:
    """解压后递归复检目标目录：拒绝符号链接 / 非普通文件并统计实际文件与体积。"""
    files: List[str] = []
    total = 0
    for dirpath, dirnames, filenames in os.walk(dest_abs, topdown=True, followlinks=False):
        for dirname in list(dirnames):
            full_path = os.path.join(dirpath, dirname)
            if os.path.islink(full_path):
                raise ArchiveError(
                    "解压结果包含符号链接目录，已拒绝: "
                    f"{_display(os.path.relpath(full_path, dest_abs))}"
                )
        dirnames.sort()
        for filename in sorted(filenames):
            full_path = os.path.join(dirpath, filename)
            relative = os.path.relpath(full_path, dest_abs).replace(os.sep, "/")
            if os.path.islink(full_path):
                raise ArchiveError(f"解压结果包含符号链接，已拒绝: {_display(relative)}")
            try:
                info = os.lstat(full_path)
            except OSError as exc:
                raise ArchiveError(
                    f"无法读取解压结果: {_display(relative)}（{_display(exc)}）"
                ) from exc
            if not stat.S_ISREG(info.st_mode):
                raise ArchiveError(f"解压结果包含非普通文件，已拒绝: {_display(relative)}")
            files.append(relative)
            total += int(info.st_size)
            _check_entry_limits(len(files), total, file_limit, byte_limit)
    files.sort()
    return files, total


def _detect_source_root(dest_abs: str) -> str:
    """只有一个顶层目录时返回它（Mod 根目录），否则返回目标目录本身。"""
    try:
        entries = sorted(os.listdir(dest_abs))
    except OSError:  # pragma: no cover - 目标目录此时必然存在
        return dest_abs
    if len(entries) == 1:
        only = os.path.join(dest_abs, entries[0])
        if os.path.isdir(only) and not os.path.islink(only):
            return only
    return dest_abs


# ---------------------------------------------------------------------------
# 对外 API
# ---------------------------------------------------------------------------


def inspect_archive(
    path: Any,
    *,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_BYTES,
    runner: Any = None,
) -> Dict[str, Any]:
    """解压前检查压缩包，返回 JSON-safe 的目录清单。

    参数
    ----
    path:
        压缩包路径（str 或 pathlib.Path）。不存在 / 非普通文件 / 符号链接直接抛
        :class:`ArchiveError`。
    max_files / max_bytes:
        条目数 / 解压后总大小上限，超限抛 :class:`ArchiveError`（不做静默截断）。
    runner:
        可选，检查 7z/rar 时注入的外部命令执行器（签名 ``runner(argv, cwd)``）；
        zip/tar 不使用。不传时自动在 PATH 中查找 7z。

    返回
    ----
    ``{"format": "zip"|"tar"|"7z"|"rar",
       "entries": [{"name": str, "size": int}, ...],
       "total_size": int, "root_prefix": str, "file_count": int,
       "warnings": [str, ...]}``

    拒绝空包、路径穿越 / 绝对路径 / 盘符、符号链接、加密包、超限、分卷、损坏包。
    """
    file_limit, byte_limit = _normalize_limits(max_files, max_bytes)
    archive_path = _require_archive_file(path)
    _reject_multi_volume(archive_path)
    archive_format = detect_format(archive_path)
    if archive_format is None:
        raise ArchiveError(
            f"不支持的压缩包格式: {_display(os.path.basename(archive_path))}"
        )

    if archive_format == "zip":
        archive = _open_zip(archive_path)
        with archive:
            plan, warnings = _zip_plan(archive, file_limit, byte_limit)
        entries = [{"name": name, "size": size} for name, size, _info in plan]
    elif archive_format == "tar":
        archive = _open_tar(archive_path)
        with archive:
            plan = _tar_plan(archive, file_limit, byte_limit)
        entries = [{"name": name, "size": size} for name, size, _member in plan]
        warnings = []
    else:
        entries, warnings = _inspect_external_entries(
            archive_path, archive_format, file_limit, byte_limit, runner
        )

    names = [entry["name"] for entry in entries]
    total_size = sum(int(entry["size"]) for entry in entries)
    logger.debug(
        "inspect_archive: format=%s files=%d bytes=%d", archive_format, len(entries), total_size
    )
    return {
        "format": archive_format,
        "entries": entries,
        "total_size": total_size,
        "root_prefix": _root_prefix(names),
        "file_count": len(entries),
        "warnings": list(warnings),
    }


def extract_archive(
    path: Any,
    dest_dir: Any,
    *,
    runner: Any = None,
    max_files: int = MAX_FILES,
    max_bytes: int = MAX_BYTES,
) -> Dict[str, Any]:
    """把压缩包安全解压到 ``dest_dir``，返回可安装的源目录信息。

    参数
    ----
    path:
        压缩包路径（zip / tar / 7z / rar）。
    dest_dir:
        解压目标目录。不存在会自动创建；目标里原有内容不会删除（但应尽量传空
        目录，解压后的实际文件数 / 体积复检会把原有内容一并计入）。
    runner:
        7z/rar 外部命令执行器，签名 ``runner(argv, cwd)``，默认
        :func:`_default_runner`（``subprocess.run``）。不传时自动查找 PATH 中的
        7z；找不到抛可读错误。zip/tar 不使用 runner。
    max_files / max_bytes:
        条目数 / 解压后总大小上限，超限抛 :class:`ArchiveError`。

    返回
    ----
    ``{"source_root": str, "files": [相对 dest_dir 的 posix 路径...],
       "skipped": [], "format": "zip"|"tar"|"7z"|"rar"}``

    解压后如果只有一个顶层目录，``source_root`` 指向它（Mod 根目录），否则指向
    ``dest_dir``。``files`` 相对 ``dest_dir``；``skipped`` 目前恒为空列表（不安全
    条目整包拒绝而不是跳过），保留字段用于向后兼容。

    7z/rar 纵深防护：解压前本函数自己调用 :func:`inspect_archive`（不依赖调用方
    先检查），解压后做三项复检——目标目录上级不能多出兄弟条目（拦截 ``..`` 越界
    写入）、实际普通文件集必须与 inspect 清单一致（允许目录 / 顺序差异）、
    再走 :func:`_scan_extracted` 的符号链接与体积上限检查；任一失败都清理本次写入。

    无论成功失败，本函数都不执行压缩包内任何文件、不联网。
    """
    file_limit, byte_limit = _normalize_limits(max_files, max_bytes)
    archive_path = _require_archive_file(path)
    _reject_multi_volume(archive_path)
    archive_format = detect_format(archive_path)
    if archive_format is None:
        raise ArchiveError(
            f"不支持的压缩包格式: {_display(os.path.basename(archive_path))}"
        )

    expected_names: List[str] = []
    executable = ""
    if archive_format in ("7z", "rar"):
        # 内部强制 inspect：即使调用方跳过检查，解压阶段也有完整清单可做复检。
        inspected = inspect_archive(
            archive_path,
            max_files=file_limit,
            max_bytes=byte_limit,
            runner=runner,
        )
        expected_names = [
            str(entry.get("name") or "")
            for entry in inspected.get("entries") or []
            if isinstance(entry, Mapping)
        ]
        executable = _resolve_seven_zip(runner, "解压")

    dest_abs, existed_before = _prepare_dest_dir(dest_dir)
    top_before = set(os.listdir(dest_abs)) if existed_before else set()
    parent_dir = os.path.dirname(dest_abs)
    parent_before = _list_dir_names(parent_dir)
    dest_files_before = _relative_regular_files(dest_abs) if existed_before else set()
    created: List[str] = []

    try:
        if archive_format == "zip":
            _extract_zip(archive_path, dest_abs, file_limit, byte_limit, created)
        elif archive_format == "tar":
            _extract_tar(archive_path, dest_abs, file_limit, byte_limit, created)
        else:
            _extract_external(archive_path, dest_abs, executable, runner)
            _remove_ignored_entries(dest_abs)
            _verify_external_result(
                dest_abs,
                expected_names,
                dest_files_before,
                parent_dir,
                parent_before,
            )

        files, _total_size = _scan_extracted(dest_abs, file_limit, byte_limit)
        if not files:
            raise ArchiveError("解压结果为空（压缩包不包含任何文件）")
        source_root = _detect_source_root(dest_abs)
    except BaseException:
        _cleanup_after_failure(
            dest_abs,
            existed_before,
            top_before,
            created,
            parent_dir=parent_dir,
            parent_before=parent_before,
        )
        raise

    logger.debug(
        "extract_archive: format=%s files=%d root=%s",
        archive_format,
        len(files),
        source_root,
    )
    return {
        "source_root": source_root,
        "files": files,
        "skipped": [],
        "format": archive_format,
    }
