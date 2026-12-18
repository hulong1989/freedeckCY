"""defaults 资源路径解析：兼容 Decky Store 的扁平布局。

同一种插件在不同安装方式下，`defaults/` 的落盘位置不同：

- GitHub Release / 本地 `make package` / 源码开发：`<plugin_root>/defaults/<rel>`
- Decky Plugin Store 的源码构建（Decky CLI 0.0.7 的 `zip_path` 会 strip 掉
  `defaults` 前缀，已被线上 store zip 证实）：`<plugin_root>/<rel>`

所以读取 `defaults` 资源时应当**优先**找传统路径，找不到再回退到插件根下的同名相对路径。
没有文件时返回值仍是传统 `defaults/...` 路径，调用方照旧用 `is_file()`/`is_dir()` 判断即可。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import List, Union

PathLike = Union[str, os.PathLike]

DEFAULTS_DIR = "defaults"


def defaults_candidates(plugin_root: PathLike, *parts: str) -> List[Path]:
    """按优先级返回 [root/defaults/<rel>, root/<rel>] 两个候选路径。"""
    root = Path(plugin_root)
    rel = Path(*parts) if parts else Path()
    return [root / DEFAULTS_DIR / rel, root / rel]


def resolve_defaults_path(plugin_root: PathLike, *parts: str) -> Path:
    """返回第一个存在的候选；都不存在时返回传统 `defaults/<rel>` 路径（便于报错/诊断）。"""
    candidates = defaults_candidates(plugin_root, *parts)
    for candidate in candidates:
        try:
            if candidate.exists():
                return candidate
        except OSError:
            continue
    return candidates[0]


__all__ = ["DEFAULTS_DIR", "defaults_candidates", "resolve_defaults_path"]
