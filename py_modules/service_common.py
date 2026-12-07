"""Service 层纯函数/小工具底座（从 tianyi_service.py 逐步拆出）。

本模块只放无业务状态、可被多个 flow/mixin 复用的 helper；不 import
tianyi_service，避免循环依赖。
"""

from __future__ import annotations

import os
import platform
import re
import shutil
import subprocess
from typing import Any, Dict

from tianyi_store import TianyiTaskRecord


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


def _task_to_view(task: TianyiTaskRecord) -> Dict[str, Any]:
    """转换任务展示结构。"""
    return {
        "task_id": task.task_id,
        "game_id": task.game_id,
        "game_title": task.game_title,
        "file_name": task.file_name,
        "status": task.status,
        "progress": round(float(task.progress), 2),
        "speed": int(task.speed),
        "error_reason": task.error_reason,
        "install_status": task.install_status,
        "install_message": task.install_message,
        "installed_path": task.installed_path,
        "post_processed": bool(task.post_processed),
        "platform": str(getattr(task, "platform", "pc") or "pc"),
        "file_size": int(getattr(task, "file_size", 0) or 0),
        "created_at": int(getattr(task, "created_at", 0) or 0),
        "group_id": str(getattr(task, "group_id", "") or ""),
        "group_total": int(getattr(task, "group_total", 0) or 0),
        "provider": str(getattr(task, "provider", "tianyi") or "tianyi"),
        "updated_at": task.updated_at,
    }


def _runtime_arch_name() -> str:
    """运行时目录使用的架构名。"""
    machine = str(platform.machine() or "").strip().lower()
    if machine in {"x86_64", "amd64"}:
        return "x86_64"
    if machine in {"aarch64", "arm64"}:
        return "aarch64"
    return machine


def _tail_text(path: str, limit: int = 200) -> str:
    """读取文本文件末尾若干行。"""
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            lines = fh.readlines()
    except Exception:
        return ""
    return "".join(lines[-max(1, int(limit)) :])


_REDACT_PATTERN = re.compile(
    r"(?i)\b(cookie|authorization|token|access_token|refresh_token|sessionkey|accesstoken|client_secret|secret|uid|pwd|randsk|bduss|stoken|ptoken|bdstoken|sign)\b(\s*[=:]\s*)([^\s;，,]+)"
)


def _write_private_file(path: str, data: bytes) -> None:
    """写 0600 文件（诊断包可能含路径/错误信息）。"""
    with open(path, "wb") as fh:
        fh.write(data)
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass


def _redact_text(text: str) -> str:
    """脱敏：替换 HOME 路径与 cookie/token 类键值。"""
    value = str(text or "")
    home = os.path.expanduser("~")
    if home and home != "/":
        value = value.replace(home, "~")
    return _REDACT_PATTERN.sub(lambda m: f"{m.group(1)}{m.group(2)}<redacted>", value)
