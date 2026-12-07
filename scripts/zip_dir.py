#!/usr/bin/env python3
"""zip_dir.py - 用 Python 标准库把目录打包成 zip（没有 zip 命令时的打包回退）。

用法:
    python3 scripts/zip_dir.py <source_dir> <archive_path>

说明:
  - 递归打包 source_dir 下的全部内容，但不把 source_dir 自身的目录名作为前缀；
    例如 source_dir=.../freedeckCY 时，zip 内条目为 freedeckCY/plugin.json 等。
    调用方通常已在临时目录里组装好 freedeckCY/ 这一层，因此顶层目录保持不变。
  - 按条目名排序遍历（字典序），相同输入在不同次运行/不同机器上条目顺序稳定。
  - 固定使用 ZIP_DEFLATED 压缩，且不跳过任何文件：staging 目录的过滤（白名单、
    __pycache__/*.pyc/node_modules 等排除项）由调用方负责，本脚本只做纯打包。
  - 保留源文件时间戳与权限位；空目录也会写入对应的目录条目。
  - 仅依赖标准库，供 scripts/package.sh 在缺少 zip 命令的 Windows/Git Bash 环境
    下生成与 `zip -qr` 相同结构的插件包。

退出码: 0 成功；2 参数错误或 source_dir 不存在。
"""

from __future__ import annotations

import os
import sys
import zipfile


def _arcname(source_dir: str, path: str) -> str:
    """返回 path 相对 source_dir 的 zip 内路径（统一使用 / 分隔）。"""
    return os.path.relpath(path, source_dir).replace(os.sep, "/")


def _iter_entries(source_dir: str):
    """按字典序深度优先遍历 source_dir，产出 (磁盘路径, zip 内路径)。"""
    for current, dirnames, filenames in os.walk(source_dir):
        dirnames.sort()
        filenames.sort()
        for dirname in dirnames:
            path = os.path.join(current, dirname)
            yield path, _arcname(source_dir, path)
        for filename in filenames:
            path = os.path.join(current, filename)
            yield path, _arcname(source_dir, path)


def zip_dir(source_dir: str, archive_path: str) -> int:
    """把 source_dir 递归打包到 archive_path，返回写入的条目数。

    source_dir 缺失或 archive_path 的父目录不存在时抛出 FileNotFoundError；
    其余打包错误（磁盘/权限等）由 zipfile/OSError 直接抛出。
    """
    if not os.path.isdir(source_dir):
        raise FileNotFoundError("源目录不存在或不是目录: %s" % source_dir)
    parent = os.path.dirname(os.path.abspath(archive_path))
    if not os.path.isdir(parent):
        raise FileNotFoundError("输出目录不存在: %s" % parent)

    count = 0
    with zipfile.ZipFile(
        archive_path,
        mode="w",
        compression=zipfile.ZIP_DEFLATED,
        allowZip64=True,
    ) as archive:
        for path, arcname in _iter_entries(source_dir):
            # zipfile 对目录会自动补尾随 "/"，对普通文件记录时间戳与权限位。
            archive.write(path, arcname)
            count += 1
    if count == 0:
        raise RuntimeError("源目录为空，没有可打包的条目: %s" % source_dir)
    return count


def _prepare_stdio() -> None:
    """非 UTF-8 终端/管道下避免中文消息触发 UnicodeEncodeError（尽力而为）。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")  # type: ignore[attr-defined]
        except (AttributeError, OSError, ValueError):
            pass


def _fail(message: str) -> int:
    print(message, file=sys.stderr)
    return 2


def main(argv: list[str]) -> int:
    _prepare_stdio()
    if len(argv) != 3:
        return _fail("用法: python3 scripts/zip_dir.py <source_dir> <archive_path>")
    source_dir = argv[1]
    archive_path = argv[2]
    try:
        count = zip_dir(source_dir, archive_path)
    except FileNotFoundError as exc:
        return _fail("zip_dir.py: %s" % exc)
    except (OSError, RuntimeError, zipfile.BadZipFile) as exc:
        return _fail("zip_dir.py: 打包失败: %s" % exc)
    size = os.path.getsize(archive_path)
    print("zip_dir.py: 已生成 %s（%d 个条目，%d 字节）" % (archive_path, count, size))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
