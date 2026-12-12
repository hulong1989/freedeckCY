"""Thunderstore 依赖解析 / 排序（纯函数，无网络、无文件 IO）。

从 Thunderstore 包详情拿到的 ``dependencies`` 是形如
``["BepInEx-BepInExPack-5.4.2100", "Author-Mod", ...]`` 的字符串列表：

- ``Author-Mod-1.2.3``：``namespace=Author`` / ``name=Mod`` / ``version=1.2.3``；
- ``Author-Mod``：不带版本，按最新版安装；

也兼容 mapping 形式（``{"namespace": ..., "name": ..., "version_number": ...}``）。

本模块只做纯逻辑，供 ``thunderstore_flow`` 编排批量安装：

- :func:`parse_dependency`：解析依赖标识；
- :func:`version_is_satisfied`：判断已安装版本是否满足依赖要求；
- :func:`topological_order`：被依赖项先安装的稳定拓扑排序，同时检测循环依赖
  （发现环时跳过回边并返回 warnings，不递归死循环）。

深度 / 节点数上限由 :data:`MAX_DEPENDENCY_DEPTH` / :data:`MAX_DEPENDENCY_NODES`
控制（测试可 monkeypatch）。
"""

from __future__ import annotations

import re
from typing import Any, Dict, List, Mapping, Optional, Sequence

__all__ = [
    "MAX_DEPENDENCY_DEPTH",
    "MAX_DEPENDENCY_NODES",
    "normalize_key",
    "dependency_full_name",
    "parse_dependency",
    "version_is_satisfied",
    "topological_order",
]

MAX_DEPENDENCY_DEPTH = 32
"""依赖递归最大深度（根包为第 0 层，最多再展开 32 层）。"""

MAX_DEPENDENCY_NODES = 200
"""依赖图最大节点数（含根包，防止异常数据把安装拖成无限队列）。"""

_VERSION_RE = re.compile(r"^\d+(?:\.\d+)*(?:[-+][0-9A-Za-z.]+)?$")
"""Thunderstore 版本号（SemVer 风格）；用于从依赖标识尾部识别版本段。"""


def normalize_key(namespace: Any, name: Any) -> str:
    """Thunderstore 包标识（``namespace-name``，大小写不敏感）。"""
    namespace_text = str(namespace or "").strip()
    name_text = str(name or "").strip()
    return f"{namespace_text}-{name_text}".casefold()


def dependency_full_name(namespace: Any, name: Any, version: Any = "") -> str:
    """构造 ``Author-Mod`` / ``Author-Mod-1.2.3`` 展示文本。"""
    namespace_text = str(namespace or "").strip()
    name_text = str(name or "").strip()
    base = f"{namespace_text}-{name_text}" if namespace_text else name_text
    version_text = str(version or "").strip()
    return f"{base}-{version_text}" if version_text else base


def parse_dependency(value: Any) -> Optional[Dict[str, str]]:
    """解析单个依赖标识，非法/空返回 ``None``。

    返回 ``{"namespace", "name", "version", "full_name", "key"}``；``version``
    为空表示依赖未指定版本（按最新版安装）。
    """
    namespace = ""
    name = ""
    version = ""
    if isinstance(value, Mapping):
        namespace = str(value.get("namespace") or "").strip()
        name = str(value.get("name") or "").strip()
        version = str(
            value.get("version_number") or value.get("version") or ""
        ).strip()
    else:
        text = str(value or "").strip()
        if not text:
            return None
        parts = [part for part in text.split("-") if part.strip()]
        if len(parts) >= 3 and _VERSION_RE.match(parts[-1]):
            version = parts.pop()
        if len(parts) < 2:
            return None
        namespace = parts[0]
        name = "-".join(parts[1:])
    if not namespace or not name:
        return None
    return {
        "namespace": namespace,
        "name": name,
        "version": version,
        "full_name": dependency_full_name(namespace, name, version),
        "key": normalize_key(namespace, name),
    }


def version_is_satisfied(installed: Any, required: Any) -> bool:
    """已安装版本是否满足依赖要求。

    依赖版本为空表示「任意已安装版本都算满足」；否则要求版本号一致
    （大小写不敏感，Thunderstore 版本号本身不区分大小写）。
    """
    installed_text = str(installed or "").strip().casefold()
    required_text = str(required or "").strip().casefold()
    if not installed_text:
        return False
    if not required_text:
        return True
    return installed_text == required_text


def _cycle_label(key: str) -> str:
    return str(key or "")


def topological_order(
    root_key: str,
    edges: Mapping[str, Sequence[str]],
    node_order: Sequence[str],
) -> Dict[str, Any]:
    """稳定拓扑排序（被依赖项在前）+ 循环依赖检测。

    :param root_key: 根包 key（``namespace-name`` 小写）。
    :param edges: ``key -> [直接依赖 key, ...]``，列表顺序即依赖声明顺序。
    :param node_order: 节点发现顺序（BFS），用于保证同层稳定排序。

    返回 ``{"order": [...], "cycles": [[key, ...]], "warnings": [...]}``。
    发现环时只记录 warning 并跳过该回边，不进入无限递归。
    """
    order: List[str] = []
    cycles: List[List[str]] = []
    warnings: List[str] = []
    state: Dict[str, int] = {}
    stack: List[str] = []
    seen_cycles: set = set()

    def visit(key: str) -> None:
        state[key] = 1
        stack.append(key)
        for child in edges.get(key) or ():
            child_state = state.get(child, 0)
            if child_state == 0:
                visit(child)
            elif child_state == 1:
                # 回边：child 仍在当前 DFS 栈上，说明成环。
                try:
                    start = stack.index(child)
                except ValueError:  # pragma: no cover - 防御性兜底
                    start = 0
                cycle = list(stack[start:]) + [child]
                signature = tuple(sorted(set(cycle)))
                if signature not in seen_cycles:
                    seen_cycles.add(signature)
                    cycles.append(cycle)
                    warnings.append(
                        "检测到循环依赖：{}（已跳过重复依赖边）".format(
                            " → ".join(_cycle_label(item) for item in cycle)
                        )
                    )
            # child_state == 2：已排序完成，直接复用。
        stack.pop()
        state[key] = 2
        order.append(key)

    candidates: List[str] = []
    if root_key:
        candidates.append(root_key)
    candidates.extend(item for item in node_order if item not in candidates)
    for key in candidates:
        if state.get(key, 0) == 0:
            visit(key)
    return {"order": order, "cycles": cycles, "warnings": warnings}
