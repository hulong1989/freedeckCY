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

import importlib
from typing import Any, Dict, List, Mapping

__all__ = ["ThunderstoreFlowMixin"]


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

    async def install_thunderstore_mod(
        self,
        game_id: str = "",
        namespace: str = "",
        name: str = "",
        version: str = "",
    ) -> Dict[str, Any]:
        """解析 Thunderstore 下载地址并复用 URL 安装链路装到指定游戏。

        返回现有 URL 安装结果，并额外带 ``source``（合并来源摘要）与
        ``thunderstore``（source=thunderstore / page_url / version 等来源元数据）。
        """
        record, target, game_root = self._require_installed_game_record(game_id)
        del record
        module = self._thunderstore_client_module()
        try:
            resolved = await module.resolve_install(
                namespace, name, version=str(version or "").strip()
            )
        except Exception as exc:
            raise ValueError(self._thunderstore_error_text(exc)) from exc
        payload = dict(resolved) if isinstance(resolved, Mapping) else {}
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("Thunderstore 未返回可用的下载地址")
        resolved_version = str(payload.get("version") or "").strip()
        resolved_namespace = str(payload.get("namespace") or namespace or "").strip()
        resolved_name = str(payload.get("name") or name or "").strip()
        thunderstore_source = {
            "source": "thunderstore",
            "page_url": str(payload.get("page_url") or "").strip(),
            "version": resolved_version,
            "namespace": resolved_namespace,
            "name": resolved_name,
            "community": str(payload.get("community") or "").strip(),
            "download_url": download_url,
            "filename": str(payload.get("filename") or "").strip(),
        }
        result = await self.install_game_mod_from_url(target, download_url)
        existing = result.get("source")
        merged_source = dict(existing) if isinstance(existing, Mapping) else {}
        merged_source.update(
            {
                "source": "thunderstore",
                "kind": "thunderstore",
                "page_url": thunderstore_source["page_url"]
                or str(merged_source.get("page_url") or ""),
                "version": resolved_version,
                "namespace": resolved_namespace,
                "name": resolved_name,
                "community": thunderstore_source["community"]
                or str(merged_source.get("community") or ""),
                "download_url": download_url,
            }
        )
        result["source"] = merged_source
        result["thunderstore"] = thunderstore_source
        if not result.get("game_root"):
            result["game_root"] = game_root
        return result
