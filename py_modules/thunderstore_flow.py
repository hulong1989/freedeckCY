"""Mods 域：Thunderstore 市场编排（社区匹配 / 搜索 / 详情 / 安装）。

从 ``mods_flow.py`` 独立出来的 mixin，避免 Mods 核心文件继续膨胀：

- 网络能力全部在 ``thunderstore_client``（纯 async + aiohttp，只访问
  thunderstore.io）；
- 这里只做编排与结果归一化，真正落盘安装复用
  :meth:`ModInstallFlowMixin.install_game_mod_from_url`，URL 校验、下载、
  解压、元数据、依赖分析与回滚语义与「从链接安装」完全一致；
- 不反向 import ``tianyi_service``，只依赖 self 与叶子模块。
"""

from __future__ import annotations

import asyncio
import importlib
import inspect
from collections import deque
from typing import Any, Dict, List, Mapping, Optional, Tuple

import decky

__all__ = ["ThunderstoreFlowMixin", "THUNDERSTORE_PROGRESS_EVENT"]

THUNDERSTORE_PROGRESS_EVENT = "thunderstore_install_progress"
"""后端 -> 前端批量安装进度事件名（``decky.emit`` / ``api.addEventListener``）。

事件负载只含包标识 / 版本 / 序号 / 动作，不含 token、cookie 或下载票据。
"""

THUNDERSTORE_DEPENDENCY_POLICIES = ("install", "skip")
"""依赖安装策略：install=安装缺失依赖（默认），skip=只解析/提示不安装。"""

THUNDERSTORE_MAX_WARNINGS = 64
"""返回给前端 / 写入结果的 warnings 上限（防止异常依赖图把结果撑爆）。"""


class ThunderstoreFlowMixin:
    """Thunderstore 市场 RPC 背后的服务方法。"""

    @classmethod
    def _thunderstore_client_module(cls) -> Any:
        """Thunderstore 市场客户端（thunderstore_client：纯 async + aiohttp）。"""
        try:
            return importlib.import_module("thunderstore_client")
        except Exception as exc:
            raise ValueError("Thunderstore 市场核心模块不可用") from exc

    @staticmethod
    def _thunderstore_error_text(exc: BaseException) -> str:
        """把 Thunderstore 客户端异常转成可展示中文（空消息用兜底文案）。"""
        text = str(exc or "").strip()
        return text or "Thunderstore 请求失败"

    @staticmethod
    def _thunderstore_community_option(value: Any) -> Dict[str, Any]:
        """把客户端社区对象归一化为前端选项（identifier/name/package_count）。"""
        if not isinstance(value, Mapping):
            return {}
        identifier = str(value.get("identifier") or "").strip()
        if not identifier:
            return {}
        package_count = value.get("package_count")
        try:
            package_count = (
                None if package_count is None else max(0, int(package_count))
            )
        except (TypeError, ValueError):
            package_count = None
        return {
            "identifier": identifier,
            "name": str(value.get("name") or identifier).strip() or identifier,
            "package_count": package_count,
        }

    async def _thunderstore_community_options(
        self, module: Any
    ) -> List[Dict[str, Any]]:
        """读取全部社区并归一化；客户端错误转成可展示 ValueError。"""
        try:
            items = await module.list_communities()
        except Exception as exc:
            raise ValueError(self._thunderstore_error_text(exc)) from exc
        options: List[Dict[str, Any]] = []
        seen = set()
        for item in items if isinstance(items, list) else []:
            option = self._thunderstore_community_option(item)
            identifier = option.get("identifier") if option else ""
            if not identifier or identifier in seen:
                continue
            seen.add(identifier)
            options.append(option)
        return options

    async def _thunderstore_needs_community_result(
        self,
        module: Any,
        *,
        game_id: str,
        game_title: str,
        query: str,
        message: str,
        limit: int = 200,
    ) -> Dict[str, Any]:
        """自动匹配失败时返回候选社区列表，供前端手动选择。"""
        options = await self._thunderstore_community_options(module)
        return {
            "game_id": game_id,
            "game_title": game_title,
            "needs_community": True,
            "community": None,
            "community_auto": False,
            "query": query,
            "page": 1,
            "page_size": 20,
            "total": 0,
            "next": None,
            "results": [],
            "communities": options[: max(1, int(limit))],
            "message": message,
        }

    async def list_thunderstore_communities(
        self, query: str = "", limit: int = 100
    ) -> Dict[str, Any]:
        """Thunderstore 社区列表（进程内缓存；支持本地搜索与条数上限）。"""
        module = self._thunderstore_client_module()
        options = await self._thunderstore_community_options(module)
        keyword = str(query or "").strip().casefold()
        if keyword:
            options = [
                option
                for option in options
                if keyword in option["identifier"].casefold()
                or keyword in option["name"].casefold()
            ]
        try:
            limit_value = max(1, min(500, int(limit)))
        except (TypeError, ValueError):
            limit_value = 100
        return {
            "items": options[:limit_value],
            "total": len(options),
            "query": str(query or "").strip(),
            "limit": limit_value,
        }

    async def search_thunderstore_mods(
        self,
        game_id: str = "",
        query: str = "",
        community: str = "",
        page: int = 1,
    ) -> Dict[str, Any]:
        """搜索 Thunderstore Mod；未指定社区时按游戏标题自动匹配。

        匹配不到社区（或未安装 / 没有游戏标题）时返回 ``needs_community=True``
        和候选社区列表，不发起搜索请求。
        """
        module = self._thunderstore_client_module()
        target = self._mod_path_component(game_id, "game_id")
        query_text = str(query or "").strip()
        community_text = str(community or "").strip()
        record = self._find_installed_record(game_id=target)
        game_title = (
            str(getattr(record, "game_title", "") or "").strip()
            if record is not None
            else ""
        )
        community_auto = False
        if community_text:
            community_option: Dict[str, Any] = {
                "identifier": community_text,
                "name": "",
                "package_count": None,
            }
        else:
            if not game_title:
                return await self._thunderstore_needs_community_result(
                    module,
                    game_id=target,
                    game_title="",
                    query=query_text,
                    message="未读取到游戏标题，请手动选择 Thunderstore 社区",
                )
            try:
                matched = await module.find_community(game_title)
            except Exception as exc:
                raise ValueError(self._thunderstore_error_text(exc)) from exc
            identifier = ""
            if isinstance(matched, Mapping):
                identifier = str(matched.get("identifier") or "").strip()
            if not identifier:
                return await self._thunderstore_needs_community_result(
                    module,
                    game_id=target,
                    game_title=game_title,
                    query=query_text,
                    message="未自动匹配到 Thunderstore 社区，请手动选择",
                )
            community_text = identifier
            community_auto = True
            community_option = self._thunderstore_community_option(matched) or {
                "identifier": identifier,
                "name": "",
                "package_count": None,
            }
        try:
            searched = await module.search_mods(community_text, query_text, page=page)
        except Exception as exc:
            raise ValueError(self._thunderstore_error_text(exc)) from exc
        payload = dict(searched) if isinstance(searched, Mapping) else {}
        return {
            "game_id": target,
            "game_title": game_title,
            "needs_community": False,
            "community": community_option,
            "community_auto": community_auto,
            "query": str(payload.get("query") or query_text),
            "page": int(payload.get("page") or 1),
            "page_size": int(payload.get("page_size") or 20),
            "total": max(0, int(payload.get("total") or 0)),
            "next": payload.get("next"),
            "results": [
                dict(item)
                for item in (payload.get("results") or [])
                if isinstance(item, Mapping)
            ],
            "message": "",
        }

    async def get_thunderstore_mod(
        self, namespace: str = "", name: str = "", community: str = ""
    ) -> Dict[str, Any]:
        """Thunderstore Mod 详情 + 版本列表（版本列表失败只告警不阻断）。"""
        module = self._thunderstore_client_module()
        namespace_text = str(namespace or "").strip()
        name_text = str(name or "").strip()
        community_text = str(community or "").strip()
        try:
            detail = await module.get_mod(namespace_text, name_text)
        except Exception as exc:
            raise ValueError(self._thunderstore_error_text(exc)) from exc
        mod = dict(detail) if isinstance(detail, Mapping) else {}
        warnings: List[str] = []
        versions: List[Dict[str, Any]] = []
        try:
            listed = await module.list_versions(namespace_text, name_text)
            versions = [
                dict(item) for item in (listed or []) if isinstance(item, Mapping)
            ]
        except Exception as exc:
            text = self._thunderstore_error_text(exc)
            if text:
                warnings.append(text)
        page_url = str(mod.get("page_url") or "").strip()
        if community_text:
            try:
                preferred = module.community_page_url(
                    community_text, namespace_text, name_text
                )
            except Exception:
                preferred = ""
            if preferred:
                page_url = str(preferred)
        return {
            "namespace": str(mod.get("namespace") or namespace_text),
            "name": str(mod.get("name") or name_text),
            "community": community_text,
            "page_url": page_url,
            "mod": mod,
            "versions": versions,
            "warnings": warnings,
        }

    # ------------------- Thunderstore 依赖解析 / 批量安装 -------------------

    @classmethod
    def _thunderstore_dependencies_module(cls) -> Any:
        """依赖图纯逻辑模块（thunderstore_dependencies：解析/排序/环检测）。"""
        try:
            return importlib.import_module("thunderstore_dependencies")
        except Exception as exc:
            raise ValueError("Thunderstore 依赖解析模块不可用") from exc

    @staticmethod
    def _thunderstore_dependency_policy(value: Any) -> str:
        """依赖策略归一化：仅接受 install / skip，其余回落到 install。"""
        text = str(value or "").strip().lower()
        return text if text in THUNDERSTORE_DEPENDENCY_POLICIES else "install"

    @staticmethod
    def _thunderstore_include_dependencies(value: Any, default: bool = True) -> bool:
        """``include_dependencies`` 归一化（兼容前端传 "false" 字符串）。"""
        if isinstance(value, bool):
            return value
        if value is None:
            return bool(default)
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n", ""}:
            return False
        return bool(default)

    async def _thunderstore_emit_progress(self, payload: Mapping[str, Any]) -> None:
        """向前端广播批量安装进度（best-effort，失败绝不阻断安装）。"""
        emit = getattr(decky, "emit", None)
        if not callable(emit):
            return
        try:
            result = emit(THUNDERSTORE_PROGRESS_EVENT, dict(payload or {}))
            if inspect.isawaitable(result):
                await result
        except Exception:  # pragma: no cover - 事件通道异常不影响安装
            return

    @classmethod
    def _thunderstore_plan_item(cls, node: Mapping[str, Any], action: Mapping[str, Any]) -> Dict[str, Any]:
        """把依赖图节点 + 安装动作归一化为前端可展示的 JSON-safe 条目。"""
        return {
            "key": str(node.get("key") or ""),
            "namespace": str(node.get("namespace") or ""),
            "name": str(node.get("name") or ""),
            "version": str(node.get("version") or ""),
            "full_name": str(node.get("full_name") or ""),
            "depth": max(0, int(node.get("depth") or 0)),
            "required_by": str(node.get("required_by") or ""),
            "is_root": bool(node.get("is_root")),
            "installed": bool(node.get("installed")),
            "installed_version": str(node.get("installed_version") or ""),
            "action": str(action.get("action") or "install"),
            "reason": str(action.get("reason") or ""),
            "dependencies": [str(item) for item in (node.get("dependencies") or [])],
            "dependencies_known": bool(node.get("dependencies_known")),
            "page_url": str(node.get("page_url") or ""),
        }

    def _thunderstore_installed_entry(self, node: Mapping[str, Any], result: Mapping[str, Any]) -> Dict[str, Any]:
        """单个包安装成功后的结果条目。"""
        mod = result.get("mod") if isinstance(result.get("mod"), Mapping) else {}
        return {
            "key": str(node.get("key") or ""),
            "namespace": str(node.get("namespace") or ""),
            "name": str(node.get("name") or ""),
            "version": str(node.get("version") or ""),
            "full_name": str(node.get("full_name") or ""),
            "is_root": bool(node.get("is_root")),
            "mod_id": str((mod or {}).get("id") or ""),
            "mod_name": str((mod or {}).get("name") or ""),
        }

    @staticmethod
    def _thunderstore_skipped_entry(node: Mapping[str, Any], reason: Any) -> Dict[str, Any]:
        """单个依赖被跳过的结果条目。"""
        text = str(reason or "").strip() or "已跳过"
        return {
            "key": str(node.get("key") or ""),
            "namespace": str(node.get("namespace") or ""),
            "name": str(node.get("name") or ""),
            "version": str(node.get("version") or ""),
            "full_name": str(node.get("full_name") or ""),
            "is_root": bool(node.get("is_root")),
            "installed_version": str(node.get("installed_version") or ""),
            "reason": text[:300],
        }

    @staticmethod
    def _thunderstore_failed_entry(node: Mapping[str, Any], error: Any) -> Dict[str, Any]:
        """单个包安装失败的结果条目。"""
        text = str(error or "").strip() or "安装失败"
        return {
            "key": str(node.get("key") or ""),
            "namespace": str(node.get("namespace") or ""),
            "name": str(node.get("name") or ""),
            "version": str(node.get("version") or ""),
            "full_name": str(node.get("full_name") or ""),
            "is_root": bool(node.get("is_root")),
            "error": text[:500],
        }

    def _thunderstore_apply_install_source(
        self,
        result: Dict[str, Any],
        node: Mapping[str, Any],
        game_root: str,
    ) -> None:
        """把 Thunderstore 来源摘要合并进 URL 安装结果（保持既有字段形状）。"""
        thunderstore_source = {
            "source": "thunderstore",
            "page_url": str(node.get("page_url") or "").strip(),
            "version": str(node.get("version") or "").strip(),
            "namespace": str(node.get("namespace") or "").strip(),
            "name": str(node.get("name") or "").strip(),
            "community": str(node.get("community") or "").strip(),
            "download_url": str(node.get("download_url") or "").strip(),
            "filename": str(node.get("filename") or "").strip(),
        }
        existing = result.get("source")
        merged_source = dict(existing) if isinstance(existing, Mapping) else {}
        merged_source.update(
            {
                "source": "thunderstore",
                "kind": "thunderstore",
                "page_url": thunderstore_source["page_url"]
                or str(merged_source.get("page_url") or ""),
                "version": thunderstore_source["version"],
                "namespace": thunderstore_source["namespace"],
                "name": thunderstore_source["name"],
                "community": thunderstore_source["community"]
                or str(merged_source.get("community") or ""),
                "download_url": thunderstore_source["download_url"],
            }
        )
        result["source"] = merged_source
        result["thunderstore"] = thunderstore_source
        if not result.get("game_root"):
            result["game_root"] = game_root

    async def _thunderstore_version_dependencies(
        self,
        module: Any,
        node: Dict[str, Any],
        payload: Mapping[str, Any],
    ) -> List[str]:
        """取指定版本自己的依赖列表（experimental 版本接口优先）。"""
        deps_module = self._thunderstore_dependencies_module()
        namespace = str(node.get("namespace") or "").strip()
        name = str(node.get("name") or "").strip()
        resolved_version = str(node.get("version") or "").strip()
        full_name = str(node.get("full_name") or f"{namespace}-{name}")
        warnings: List[str] = []
        dependencies: List[str] = []
        known = False
        version_getter = getattr(module, "get_mod_version", None)
        if callable(version_getter) and resolved_version:
            try:
                version_info = await version_getter(namespace, name, resolved_version)
            except Exception as exc:
                version_info = {}
                warnings.append(
                    f"读取 {full_name} 的版本依赖失败：{self._thunderstore_error_text(exc)}"
                )
            raw_dependencies = (
                version_info.get("dependencies")
                if isinstance(version_info, Mapping)
                else None
            )
            if isinstance(raw_dependencies, list):
                known = True
                for item in raw_dependencies:
                    parsed = deps_module.parse_dependency(item)
                    text = (
                        str(parsed.get("full_name") or "").strip()
                        if parsed
                        else str(item or "").strip()
                    )
                    if text and text not in dependencies:
                        dependencies.append(text)
        if not known:
            # 回退：目标版本恰好等于 latest 时，resolve_install 已带回 latest 依赖。
            latest_version = str(payload.get("latest_version") or "").strip()
            latest_dependencies = payload.get("latest_dependencies")
            if (
                latest_version
                and resolved_version
                and latest_version.casefold() == resolved_version.casefold()
                and isinstance(latest_dependencies, list)
            ):
                known = True
                for item in latest_dependencies:
                    parsed = deps_module.parse_dependency(item)
                    text = (
                        str(parsed.get("full_name") or "").strip()
                        if parsed
                        else str(item or "").strip()
                    )
                    if text and text not in dependencies:
                        dependencies.append(text)
        node["warnings"] = list(node.get("warnings") or []) + warnings
        if not known:
            node["dependencies"] = []
            node["dependencies_known"] = False
            node["warnings"].append(
                f"无法获取 {full_name} 的版本依赖列表，按无依赖处理"
            )
            return []
        node["dependencies"] = dependencies
        node["dependencies_known"] = True
        return dependencies

    async def _thunderstore_resolve_node(
        self,
        module: Any,
        namespace: Any,
        name: Any,
        version: Any = "",
        *,
        depth: int = 0,
        required_by: str = "",
    ) -> Dict[str, Any]:
        """解析单个包（根包 / 依赖），返回带下载地址与直接依赖的节点。"""
        deps_module = self._thunderstore_dependencies_module()
        namespace_text = str(namespace or "").strip()
        name_text = str(name or "").strip()
        version_text = str(version or "").strip()
        node: Dict[str, Any] = {
            "key": deps_module.normalize_key(namespace_text, name_text),
            "namespace": namespace_text,
            "name": name_text,
            "version": version_text,
            "required_version": version_text,
            "full_name": deps_module.dependency_full_name(namespace_text, name_text, version_text),
            "download_url": "",
            "filename": "",
            "page_url": "",
            "community": "",
            "dependencies": [],
            "dependencies_known": False,
            "depth": max(0, int(depth or 0)),
            "required_by": str(required_by or ""),
            "is_root": False,
            "resolve_error": "",
            "warnings": [],
        }
        if not namespace_text or not name_text:
            node["resolve_error"] = "依赖标识不完整"
            return node
        try:
            resolved = await module.resolve_install(
                namespace_text, name_text, version=version_text
            )
        except Exception as exc:
            node["resolve_error"] = self._thunderstore_error_text(exc)
            return node
        payload = dict(resolved) if isinstance(resolved, Mapping) else {}
        resolved_version = str(payload.get("version") or version_text or "").strip()
        node["version"] = resolved_version or version_text
        node["full_name"] = deps_module.dependency_full_name(
            namespace_text, name_text, node["version"]
        )
        node["download_url"] = str(payload.get("download_url") or "").strip()
        node["filename"] = str(payload.get("filename") or "").strip()
        node["page_url"] = str(payload.get("page_url") or "").strip()
        node["community"] = str(payload.get("community") or "").strip()
        known = False
        dependencies: List[str] = []
        if "dependencies_known" in payload:
            known = bool(payload.get("dependencies_known"))
        elif isinstance(payload.get("dependencies"), list):
            # 兼容只返回 dependencies 列表的旧客户端 / 测试替身。
            known = True
        raw_dependencies = payload.get("dependencies")
        if known and isinstance(raw_dependencies, list):
            for item in raw_dependencies:
                parsed = deps_module.parse_dependency(item)
                text = (
                    str(parsed.get("full_name") or "").strip()
                    if parsed
                    else str(item or "").strip()
                )
                if text and text not in dependencies:
                    dependencies.append(text)
        if not known:
            if "dependencies_known" in payload and version_text:
                # 指定版本：版本级依赖需要 experimental 版本接口。
                dependencies = await self._thunderstore_version_dependencies(
                    module, node, payload
                )
            elif isinstance(raw_dependencies, list):
                node["dependencies"] = dependencies
                node["dependencies_known"] = True
            else:
                node["warnings"].append(
                    "无法获取依赖信息，已按无依赖处理（可手动安装依赖或改用最新版本）"
                )
        else:
            node["dependencies"] = dependencies
            node["dependencies_known"] = True
        return node

    def _thunderstore_dependency_actions(
        self,
        deps_module: Any,
        nodes: Mapping[str, Mapping[str, Any]],
        node_order: List[str],
        installed: Mapping[str, Mapping[str, Any]],
        dependency_policy: str,
    ) -> Tuple[Dict[str, Dict[str, str]], List[str]]:
        """为每个依赖节点决定安装动作（skip / install）并生成告警。"""
        actions: Dict[str, Dict[str, str]] = {}
        warnings: List[str] = []
        for key in node_order:
            node = nodes.get(key) or {}
            installed_entry = installed.get(key) if isinstance(installed, Mapping) else None
            node["installed"] = bool(installed_entry)
            node["installed_version"] = (
                str(installed_entry.get("version") or "") if installed_entry else ""
            )
            if node.get("is_root"):
                actions[key] = {"action": "install", "reason": "安装选中的 Mod"}
                continue
            if node.get("resolve_error"):
                if dependency_policy == "skip":
                    actions[key] = {
                        "action": "skip",
                        "reason": "依赖解析失败，按策略仅提示不安装",
                    }
                else:
                    actions[key] = {
                        "action": "failed",
                        "reason": "依赖解析失败，已停止后续安装",
                    }
                continue
            installed_version = str(node.get("installed_version") or "")
            # 依赖标识里声明的版本；为空表示「任意版本都算满足」。
            required_version = node.get("required_version")
            if required_version is None:  # pragma: no cover - 兼容旧节点结构
                required_version = node.get("version") or ""
            required_version = str(required_version)
            if installed_entry and deps_module.version_is_satisfied(
                installed_version, required_version
            ):
                actions[key] = {
                    "action": "skip",
                    "reason": (
                        f"已安装（版本 {installed_version}）"
                        if installed_version
                        else "已安装"
                    ),
                }
                continue
            if dependency_policy == "skip":
                actions[key] = {
                    "action": "skip",
                    "reason": "按依赖策略跳过安装（dependency_policy=skip）",
                }
                continue
            if installed_entry:
                warnings.append(
                    f"依赖 {node.get('full_name') or key} 已安装版本 "
                    f"{installed_version or '未知'}，与依赖要求 {required_version or '任意版本'} "
                    "不一致，将覆盖安装"
                )
                actions[key] = {"action": "install", "reason": "版本不一致，覆盖安装"}
                continue
            actions[key] = {"action": "install", "reason": "未安装"}
        return actions, warnings

    async def _thunderstore_resolve_plan(
        self,
        module: Any,
        *,
        namespace: Any,
        name: Any,
        version: Any = "",
        installed: Optional[Mapping[str, Mapping[str, Any]]] = None,
        include_dependencies: bool = True,
        dependency_policy: str = "install",
        game_id: str = "",
        max_depth: Optional[int] = None,
        max_nodes: Optional[int] = None,
    ) -> Dict[str, Any]:
        """递归解析依赖图 + 拓扑排序 + 动作规划（只读，不安装）。"""
        deps_module = self._thunderstore_dependencies_module()
        max_depth_value = (
            deps_module.MAX_DEPENDENCY_DEPTH if max_depth is None else max(1, int(max_depth))
        )
        max_nodes_value = (
            deps_module.MAX_DEPENDENCY_NODES if max_nodes is None else max(1, int(max_nodes))
        )
        warnings: List[str] = []
        nodes: Dict[str, Dict[str, Any]] = {}
        edges: Dict[str, List[str]] = {}
        node_order: List[str] = []
        root = await self._thunderstore_resolve_node(module, namespace, name, version, depth=0)
        if root.get("resolve_error"):
            raise ValueError(str(root["resolve_error"]))
        root["is_root"] = True
        nodes[root["key"]] = root
        node_order.append(root["key"])
        warnings.extend(str(item) for item in (root.get("warnings") or []))
        await self._thunderstore_emit_progress(
            {
                "phase": "resolve",
                "game_id": str(game_id or ""),
                "index": 1,
                "total": 0,
                "namespace": root["namespace"],
                "name": root["name"],
                "version": root["version"],
                "full_name": root["full_name"],
                "is_root": True,
            }
        )
        truncated = False
        queue: deque = deque([root["key"]])
        while queue and include_dependencies:
            key = queue.popleft()
            node = nodes.get(key) or {}
            node_dependencies = list(node.get("dependencies") or [])
            if not node_dependencies:
                continue
            if int(node.get("depth") or 0) >= max_depth_value:
                warnings.append(
                    f"依赖层级超过上限（{max_depth_value} 层），已跳过 "
                    f"{node.get('full_name') or key} 的 {len(node_dependencies)} 个更深依赖"
                )
                continue
            for spec in node_dependencies:
                parsed = deps_module.parse_dependency(spec)
                if parsed is None:
                    warnings.append(f"无法解析依赖标识：{str(spec or '')[:120]}")
                    continue
                dep_key = str(parsed.get("key") or "")
                edges.setdefault(key, [])
                if dep_key == key:
                    warnings.append(f"检测到自依赖：{parsed.get('full_name') or dep_key}，已跳过")
                    if dep_key not in edges[key]:
                        edges[key].append(dep_key)
                    continue
                if dep_key in nodes:
                    existing = nodes[dep_key]
                    if (
                        parsed.get("version")
                        and existing.get("version")
                        and str(parsed["version"]).casefold()
                        != str(existing["version"]).casefold()
                    ):
                        warnings.append(
                            f"依赖版本冲突：{dep_key} 同时要求 "
                            f"{existing['version']} 与 {parsed['version']}，已保留先解析的版本"
                        )
                    if dep_key not in edges[key]:
                        edges[key].append(dep_key)
                    continue
                if len(nodes) >= max_nodes_value:
                    warnings.append(
                        f"依赖数量超过上限（{max_nodes_value} 个），已停止继续解析（可能仍有未解析依赖）"
                    )
                    truncated = True
                    break
                child = await self._thunderstore_resolve_node(
                    module,
                    parsed.get("namespace"),
                    parsed.get("name"),
                    parsed.get("version"),
                    depth=int(node.get("depth") or 0) + 1,
                    required_by=key,
                )
                child["is_root"] = False
                nodes[dep_key] = child
                node_order.append(dep_key)
                edges[key].append(dep_key)
                warnings.extend(str(item) for item in (child.get("warnings") or []))
                await self._thunderstore_emit_progress(
                    {
                        "phase": "resolve",
                        "game_id": str(game_id or ""),
                        "index": len(node_order),
                        "total": 0,
                        "namespace": child["namespace"],
                        "name": child["name"],
                        "version": child["version"],
                        "full_name": child["full_name"],
                        "is_root": False,
                    }
                )
                if not child.get("resolve_error"):
                    queue.append(dep_key)
            if truncated:
                break
        order_info = deps_module.topological_order(root["key"], edges, node_order)
        warnings.extend(str(item) for item in (order_info.get("warnings") or []))
        installed_map: Mapping[str, Mapping[str, Any]] = (
            installed if isinstance(installed, Mapping) else {}
        )
        action_map = {
            str(key): {"action": "install", "reason": ""} for key in node_order
        }
        if include_dependencies:
            action_map, action_warnings = self._thunderstore_dependency_actions(
                deps_module,
                nodes,
                node_order,
                installed_map,
                dependency_policy,
            )
            warnings.extend(action_warnings)
        else:
            for key in node_order:
                if key != root["key"]:
                    action_map[key] = {"action": "skip", "reason": "未启用依赖安装"}
                else:
                    action_map[key] = {"action": "install", "reason": "安装选中的 Mod"}
        unique_warnings: List[str] = []
        for item in warnings:
            text = str(item or "").strip()
            if text and text not in unique_warnings:
                unique_warnings.append(text)
        failed_nodes = [
            node_order_item
            for node_order_item in node_order
            if (action_map.get(node_order_item) or {}).get("action") == "failed"
        ]
        return {
            "ok": not failed_nodes,
            "root": root,
            "nodes": nodes,
            "node_order": node_order,
            "edges": edges,
            "order": [str(key) for key in (order_info.get("order") or []) if key in nodes],
            "cycles": [[str(item) for item in cycle] for cycle in (order_info.get("cycles") or [])],
            "actions": action_map,
            "warnings": unique_warnings[:THUNDERSTORE_MAX_WARNINGS],
            "include_dependencies": bool(include_dependencies),
            "dependency_policy": dependency_policy,
            "limits": {"max_depth": max_depth_value, "max_nodes": max_nodes_value},
            "truncated": bool(truncated),
        }

    def _thunderstore_cycle_labels(
        self, cycles: List[List[str]], nodes: Mapping[str, Mapping[str, Any]]
    ) -> List[List[str]]:
        """把环里的 key 转成可展示的 ``Author-Mod-version``。"""
        labels: List[List[str]] = []
        for cycle in cycles or []:
            labels.append(
                [
                    str((nodes.get(key) or {}).get("full_name") or key)
                    for key in (cycle or [])
                ]
            )
        return labels

    async def _thunderstore_installed_index(self, game_id: str) -> Dict[str, Any]:
        """读取当前游戏的已安装 Mod，按 Thunderstore 标识（namespace-name）建索引。"""
        index: Dict[str, Dict[str, Any]] = {}
        warnings: List[str] = []
        try:
            listed = await self.list_game_mods(game_id)
        except Exception as exc:
            warnings.append(
                "读取已安装 Mod 列表失败，无法判断依赖是否已安装："
                + self._thunderstore_error_text(exc)
            )
            return {"items": index, "warnings": warnings}
        items = listed.get("items") if isinstance(listed, Mapping) else None
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, Mapping):
                continue
            source = item.get("source") if isinstance(item.get("source"), Mapping) else {}
            namespace = str((source or {}).get("namespace") or "").strip()
            name = str((source or {}).get("name") or "").strip()
            if not namespace or not name:
                continue
            deps_module = self._thunderstore_dependencies_module()
            key = deps_module.normalize_key(namespace, name)
            source_version = str((source or {}).get("version") or "").strip()
            record_version = str(item.get("version") or "").strip()
            entry = {
                "key": key,
                "namespace": namespace,
                "name": name,
                "version": source_version or record_version,
                "mod_id": str(item.get("id") or ""),
                "mod_name": str(item.get("name") or ""),
                "enabled": bool(item.get("enabled")),
            }
            existing = index.get(key)
            if existing is None:
                index[key] = entry
                continue
            existing_version = str(existing.get("version") or "")
            preferred = bool(entry.get("enabled")) and not bool(existing.get("enabled"))
            if preferred or (
                bool(entry.get("enabled")) == bool(existing.get("enabled"))
                and not existing_version
                and entry.get("version")
            ):
                index[key] = entry
        return {"items": index, "warnings": warnings}

    async def resolve_thunderstore_dependencies(
        self,
        game_id: str = "",
        namespace: str = "",
        name: str = "",
        version: str = "",
    ) -> Dict[str, Any]:
        """只解析 Thunderstore 包依赖（递归 + 拓扑排序），不下载 / 不安装。

        供前端安装前预览 / 确认：返回依赖条目（版本、已安装状态、计划动作）、
        安装顺序、循环依赖与 warnings。``game_id`` 可选；提供时会读取当前游戏
        已安装 Mod 判断依赖是否已满足。
        """
        module = self._thunderstore_client_module()
        target = ""
        installed_index: Dict[str, Dict[str, Any]] = {}
        warnings: List[str] = []
        if str(game_id or "").strip():
            target = self._mod_path_component(game_id, "game_id")
            index_data = await self._thunderstore_installed_index(target)
            installed_index = dict(index_data.get("items") or {})
            warnings.extend(str(item) for item in (index_data.get("warnings") or []))
        plan = await self._thunderstore_resolve_plan(
            module,
            namespace=namespace,
            name=name,
            version=str(version or "").strip(),
            installed=installed_index,
            include_dependencies=True,
            dependency_policy="install",
            game_id=target,
        )
        nodes = plan.get("nodes") or {}
        actions = plan.get("actions") or {}
        root = plan.get("root") or {}
        items = [
            self._thunderstore_plan_item(nodes.get(key) or {}, actions.get(key) or {})
            for key in (plan.get("node_order") or [])
        ]
        combined_warnings: List[str] = []
        for item in [*warnings, *(plan.get("warnings") or [])]:
            text = str(item or "").strip()
            if text and text not in combined_warnings:
                combined_warnings.append(text)
        install_count = sum(1 for item in items if item.get("action") == "install")
        skip_count = sum(1 for item in items if item.get("action") == "skip")
        return {
            "ok": bool(plan.get("ok")),
            "game_id": target,
            "namespace": str(root.get("namespace") or "").strip(),
            "name": str(root.get("name") or "").strip(),
            "version": str(root.get("version") or "").strip(),
            "full_name": str(root.get("full_name") or "").strip(),
            "root": {
                "key": str(root.get("key") or ""),
                "namespace": str(root.get("namespace") or "").strip(),
                "name": str(root.get("name") or "").strip(),
                "version": str(root.get("version") or "").strip(),
                "full_name": str(root.get("full_name") or "").strip(),
                "installed": bool(root.get("installed")),
                "installed_version": str(root.get("installed_version") or ""),
                "dependencies": [str(item) for item in (root.get("dependencies") or [])],
                "dependencies_known": bool(root.get("dependencies_known")),
                "page_url": str(root.get("page_url") or ""),
            },
            "items": items,
            "order": [
                str((nodes.get(key) or {}).get("full_name") or key)
                for key in (plan.get("order") or [])
            ],
            "cycles": self._thunderstore_cycle_labels(
                list(plan.get("cycles") or []), nodes
            ),
            "warnings": combined_warnings[:THUNDERSTORE_MAX_WARNINGS],
            "total": len(items),
            "install_count": install_count,
            "skip_count": skip_count,
            "limits": dict(plan.get("limits") or {}),
            "truncated": bool(plan.get("truncated")),
        }

    async def install_thunderstore_mod(
        self,
        game_id: str = "",
        namespace: str = "",
        name: str = "",
        version: str = "",
        include_dependencies: Any = True,
        dependency_policy: Any = "install",
    ) -> Dict[str, Any]:
        """解析 Thunderstore 下载地址并复用 URL 安装链路装到指定游戏。

        新增「一键安装依赖」：默认递归解析选中包的依赖（含依赖的依赖）并拓扑
        排序后逐个调用 :meth:`install_game_mod_from_url`，被依赖项先安装；已安装
        且版本满足的依赖跳过，版本不一致默认覆盖安装（不静默跳过）。

        - ``include_dependencies=False``：只安装选中的包，不解析 / 不安装依赖；
        - ``dependency_policy="skip"``：仍然解析依赖用于提示，但全部跳过安装。

        返回在既有 URL 安装结果上追加：``ok`` / ``installed`` / ``skipped`` /
        ``failed`` / ``order`` / ``warnings`` / ``root`` / ``cycles`` /
        ``include_dependencies`` / ``dependency_policy`` / ``limits``。
        任一依赖失败即停止后续安装，``ok=False``，不会把整体误报成功。
        进度通过 ``decky.emit("thunderstore_install_progress", ...)`` 广播。
        """
        record, target, game_root = self._require_installed_game_record(game_id)
        del record
        module = self._thunderstore_client_module()
        include = self._thunderstore_include_dependencies(include_dependencies, True)
        policy = self._thunderstore_dependency_policy(dependency_policy)
        installed_index: Dict[str, Dict[str, Any]] = {}
        installed_warnings: List[str] = []
        if include:
            index_data = await self._thunderstore_installed_index(target)
            installed_index = dict(index_data.get("items") or {})
            installed_warnings = [
                str(item) for item in (index_data.get("warnings") or [])
            ]
        plan = await self._thunderstore_resolve_plan(
            module,
            namespace=namespace,
            name=name,
            version=str(version or "").strip(),
            installed=installed_index,
            include_dependencies=include,
            dependency_policy=policy,
            game_id=target,
        )
        root = plan.get("root") or {}
        if not str(root.get("download_url") or "").strip():
            raise ValueError("Thunderstore 未返回可用的下载地址")
        nodes = plan.get("nodes") or {}
        actions = plan.get("actions") or {}
        order = [str(key) for key in (plan.get("order") or [])]
        if not order:
            order = [str(root.get("key") or "")]
        installed_items: List[Dict[str, Any]] = []
        skipped_items: List[Dict[str, Any]] = []
        failed_items: List[Dict[str, Any]] = []
        root_result: Dict[str, Any] = {}
        stopped = False
        total = len(order)
        install_total = sum(
            1
            for order_key in order
            if str((actions.get(order_key) or {}).get("action") or "") == "install"
        )
        install_position = 0
        for key in order:
            node = nodes.get(key) or {}
            action = actions.get(key) or {"action": "skip", "reason": ""}
            if stopped:
                skipped_items.append(
                    self._thunderstore_skipped_entry(
                        node, "依赖安装失败后已停止，未执行"
                    )
                )
                continue
            if action.get("action") == "skip":
                skipped_items.append(
                    self._thunderstore_skipped_entry(
                        node, action.get("reason")
                    )
                )
                continue
            if action.get("action") == "failed":
                failed_items.append(
                    self._thunderstore_failed_entry(
                        node, node.get("resolve_error") or "依赖解析失败"
                    )
                )
                stopped = True
                continue
            download_url = str(node.get("download_url") or "").strip()
            if not download_url:
                failed_items.append(
                    self._thunderstore_failed_entry(node, "缺少可用的下载地址")
                )
                stopped = True
                continue
            install_position += 1
            await self._thunderstore_emit_progress(
                {
                    "phase": "install",
                    "game_id": target,
                    "index": install_position,
                    "total": install_total,
                    "namespace": str(node.get("namespace") or ""),
                    "name": str(node.get("name") or ""),
                    "version": str(node.get("version") or ""),
                    "full_name": str(node.get("full_name") or key),
                    "is_root": bool(node.get("is_root")),
                    "action": "install",
                }
            )
            try:
                result = await self.install_game_mod_from_url(target, download_url)
            except Exception as exc:
                failed_items.append(
                    self._thunderstore_failed_entry(
                        node, self._thunderstore_error_text(exc)
                    )
                )
                stopped = True
                continue
            result_dict = dict(result) if isinstance(result, Mapping) else {}
            installed_items.append(
                self._thunderstore_installed_entry(node, result_dict)
            )
            if node.get("is_root"):
                root_result = result_dict
                self._thunderstore_apply_install_source(root_result, node, game_root)
                # 把 Thunderstore 来源（namespace/name/version/page_url）补写进
                # metadata sidecar：URL 安装链路只按下载 URL 推导，显式补一次更稳。
                self._persist_mod_install_source(target, root_result)
        root_installed = any(bool(item.get("is_root")) for item in installed_items)
        root_failed = any(bool(item.get("is_root")) for item in failed_items)
        root_skipped = any(bool(item.get("is_root")) for item in skipped_items)
        ok = bool(root_installed) and not failed_items
        warnings: List[str] = []
        for item in [
            *installed_warnings,
            *(plan.get("warnings") or []),
            *(root_result.get("warnings") or []),
        ]:
            text = str(item or "").strip()
            if text and text not in warnings:
                warnings.append(text)
        if root_installed:
            root_status = "installed"
        elif root_failed:
            root_status = "failed"
        elif root_skipped:
            root_status = "skipped"
        else:  # pragma: no cover - 正常情况下根包总会有一次动作
            root_status = "skipped"
        data: Dict[str, Any] = dict(root_result)
        data["ok"] = ok
        data["game_id"] = target
        data["include_dependencies"] = bool(include)
        data["dependency_policy"] = policy
        data["installed"] = installed_items
        data["skipped"] = skipped_items
        data["failed"] = failed_items
        data["order"] = [
            str((nodes.get(key) or {}).get("full_name") or key) for key in order
        ]
        data["cycles"] = self._thunderstore_cycle_labels(
            list(plan.get("cycles") or []), nodes
        )
        data["warnings"] = warnings[:THUNDERSTORE_MAX_WARNINGS]
        data["root"] = {
            "key": str(root.get("key") or ""),
            "namespace": str(root.get("namespace") or "").strip(),
            "name": str(root.get("name") or "").strip(),
            "version": str(root.get("version") or "").strip(),
            "full_name": str(root.get("full_name") or "").strip(),
            "status": root_status,
            "already_installed": bool(root.get("installed")),
            "already_installed_version": str(root.get("installed_version") or ""),
            "dependencies": [
                str(item) for item in (root.get("dependencies") or [])
            ],
            "dependencies_known": bool(root.get("dependencies_known")),
            "page_url": str(root.get("page_url") or ""),
        }
        data["limits"] = dict(plan.get("limits") or {})
        if not ok:
            data["message"] = self._thunderstore_failure_message(
                installed_items, failed_items
            )
        elif not str(data.get("message") or "").strip():
            data["message"] = "已从 Thunderstore 安装 Mod"
        await self._thunderstore_emit_progress(
            {
                "phase": "done",
                "game_id": target,
                "ok": bool(ok),
                "installed": len(installed_items),
                "skipped": len(skipped_items),
                "failed": len(failed_items),
                "total": total,
            }
        )
        return data

    @staticmethod
    def _thunderstore_failure_message(
        installed_items: List[Mapping[str, Any]],
        failed_items: List[Mapping[str, Any]],
    ) -> str:
        """批量安装失败时的可展示汇总（不把部分成功误报为整体成功）。"""
        installed_count = len(installed_items)
        if failed_items:
            first = failed_items[0]
            name = str(first.get("full_name") or first.get("name") or "依赖")
            error = str(first.get("error") or "安装失败")
            return (
                f"安装未完成：已安装 {installed_count} 个 Mod，"
                f"失败 1 个（{name}：{error}）"
            )
        return f"安装未完成：已安装 {installed_count} 个 Mod"
