"""Service 层纯函数/小工具底座（从 tianyi_service.py 逐步拆出）。

本模块只放无业务状态、可被多个 flow/mixin 复用的 helper；不 import
tianyi_service，避免循环依赖。
"""

from __future__ import annotations

import os
import shutil
import subprocess
from typing import Any


def _safe_int(value: Any, default: int = 0) -> int:
    """安全解析整数。"""
    try:
        return int(value)
    except Exception:
        return default


def _is_within_dir(path: str, base: str) -> bool:
    """判断 path 是否位于 base 目录之内。

    用 `os.path.commonpath` 而不是 `startswith`：后者会把 `/a/bc` 误判为 `/a/b`
    的子路径，也可能被 `../` 逃逸。
    """
    try:
        base_real = os.path.realpath(os.path.expanduser(str(base or "")))
        target_real = os.path.realpath(os.path.expanduser(str(path or "")))
        if not base_real or not target_real:
            return False
        if target_real == base_real:
            return True
        return os.path.commonpath([base_real, target_real]) == base_real
    except Exception:
        return False


def _launch_external(target: str) -> None:
    """用 xdg-open / gio 拉起 URL 或目录（后端与浏览器同一台机器）。"""
    value = str(target or "").strip()
    if not value:
        raise ValueError("目标为空")
    opener = shutil.which("xdg-open")
    if opener:
        command = [opener, value]
    else:
        gio = shutil.which("gio")
        if not gio:
            raise ValueError("当前环境没有 xdg-open/gio，无法拉起到外部程序")
        command = [gio, "open", value]
    subprocess.Popen(
        command,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
