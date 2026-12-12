"""Mods 域：GameBanana（香蕉网）市场编排（游戏匹配 / 搜索 / 详情 / 安装）。

与 ``thunderstore_flow.py`` 并列的独立 mixin：

- 网络能力全部在 ``gamebanana_client``（纯 async + aiohttp，只访问
  gamebanana.com 及其图片 / 下载子域）；
- 这里只做编排与结果归一化，真正落盘安装复用
  :meth:`ModInstallFlowMixin.install_game_mod_from_url`，URL 校验、下载、
  解压、元数据、依赖分析与回滚语义与「从链接安装」完全一致；
- 不反向 import ``tianyi_service``，只依赖 self 与叶子模块；
- 不携带任何账号 / token（GameBanana API 无需鉴权）。
"""

from __future__ import annotations

import importlib
from typing import Any, Dict, List, Mapping, Optional

__all__ = ["GameBananaFlowMixin", "GAMEBANANA_MAX_CANDIDATE_GAMES"]

GAMEBANANA_MAX_CANDIDATE_GAMES = 60
"""自动匹配失败时返回给前端的候选游戏上限。"""


class GameBananaFlowMixin:
    """GameBanana 市场 RPC 背后的服务方法。"""

    @classmethod
    def _gamebanana_client_module(cls) -> Any:
        """GameBanana 市场客户端（gamebanana_client：纯 async + aiohttp）。"""
        try:
            return importlib.import_module("gamebanana_client")
        except Exception as exc:
            raise ValueError("GameBanana 市场核心模块不可用") from exc

    @staticmethod
    def _gamebanana_error_text(exc: BaseException) -> str:
        """把 GameBanana 客户端异常转成可展示中文（空消息用兜底文案）。"""
        text = str(exc or "").strip()
        return text or "GameBanana 请求失败"

    @staticmethod
    def _gamebanana_game_option(value: Any) -> Dict[str, Any]:
        """把客户端游戏对象归一化为前端选项（id/name/abbreviation/icon）。"""
        if not isinstance(value, Mapping):
            return {}
        try:
            game_id = int(value.get("id") or value.get("game_id") or 0)
        except (TypeError, ValueError):
            game_id = 0
        if game_id <= 0:
            return {}
        name = str(value.get("name") or value.get("game_name") or "").strip()
        return {
            "id": game_id,
            "name": name or f"GameBanana 游戏 {game_id}",
            "abbreviation": str(value.get("abbreviation") or "").strip(),
            "icon": str(value.get("icon") or "").strip(),
            "profile_url": str(value.get("profile_url") or "").strip(),
        }

    async def _gamebanana_candidate_games(
        self, module: Any, game_title: str
    ) -> List[Dict[str, Any]]:
        """自动匹配失败时拉取候选游戏（标题为空则不请求网络）。"""
        title = str(game_title or "").strip()
        if not title:
            return []
        try:
            searched = await module.search_games(title)
        except Exception as exc:
            raise ValueError(self._gamebanana_error_text(exc)) from exc
        results = searched.get("results") if isinstance(searched, Mapping) else []
        options: List[Dict[str, Any]] = []
        seen = set()
        for item in results if isinstance(results, list) else []:
            option = self._gamebanana_game_option(item)
            game_id = option.get("id") if option else 0
            if not game_id or game_id in seen:
                continue
            seen.add(game_id)
            options.append(option)
            if len(options) >= GAMEBANANA_MAX_CANDIDATE_GAMES:
                break
        return options

    async def search_gamebanana_mods(
        self,
        game_id: str = "",
        query: str = "",
        page: int = 1,
        gb_game_id: Any = "",
        gb_game_name: str = "",
    ) -> Dict[str, Any]:
        """搜索 / 浏览 GameBanana Mod；未指定 GameBanana 游戏时按游戏标题自动匹配。

        - ``game_id``：freedeckCY 的已安装游戏 ID（读取记录里的游戏标题）；
        - ``gb_game_id`` / ``gb_game_name``：前端手动选择候选游戏时透传；
        - 匹配不到 GameBanana 游戏（或未读取到游戏标题）时返回
          ``needs_game=True`` + 候选 ``games``，不发起 Mod 搜索。
        """
        module = self._gamebanana_client_module()
        target = self._mod_path_component(game_id, "game_id")
        query_text = str(query or "").strip()
        record = self._find_installed_record(game_id=target)
        game_title = (
            str(getattr(record, "game_title", "") or "").strip()
            if record is not None
            else ""
        )
        game_option: Dict[str, Any] = {}
        game_auto = False
        if str(gb_game_id or "").strip():
            try:
                game_id_value = int(str(gb_game_id).strip())
            except (TypeError, ValueError) as exc:
                raise ValueError("GameBanana 游戏 ID 不合法") from exc
            if game_id_value <= 0:
                raise ValueError("GameBanana 游戏 ID 不合法")
            game_option = self._gamebanana_game_option(
                {"id": game_id_value, "name": gb_game_name}
            )
        else:
            if not game_title:
                candidates = await self._gamebanana_candidate_games(module, "")
                return {
                    "game_id": target,
                    "game_title": "",
                    "needs_game": True,
                    "game": None,
                    "game_auto": False,
                    "query": query_text,
                    "page": 1,
                    "page_size": 15,
                    "total": 0,
                    "next": None,
                    "results": [],
                    "games": candidates,
                    "message": "未读取到游戏标题，请手动选择 GameBanana 游戏",
                }
            try:
                matched = await module.match_game(game_title)
            except Exception as exc:
                raise ValueError(self._gamebanana_error_text(exc)) from exc
            game_option = self._gamebanana_game_option(matched)
            if not game_option:
                candidates = await self._gamebanana_candidate_games(module, game_title)
                return {
                    "game_id": target,
                    "game_title": game_title,
                    "needs_game": True,
                    "game": None,
                    "game_auto": False,
                    "query": query_text,
                    "page": 1,
                    "page_size": 15,
                    "total": 0,
                    "next": None,
                    "results": [],
                    "games": candidates,
                    "message": "未自动匹配到 GameBanana 游戏，请手动选择",
                }
            game_auto = True
        try:
            listed = await module.list_mods(
                game_option["id"],
                page=page,
                query=query_text,
            )
        except Exception as exc:
            raise ValueError(self._gamebanana_error_text(exc)) from exc
        payload = dict(listed) if isinstance(listed, Mapping) else {}
        results = [
            dict(item)
            for item in (payload.get("results") or [])
            if isinstance(item, Mapping)
        ]
        return {
            "game_id": target,
            "game_title": game_title,
            "needs_game": False,
            "game": game_option,
            "game_auto": game_auto,
            "query": str(payload.get("query") or query_text),
            "page": max(1, int(payload.get("page") or 1)),
            "page_size": max(1, int(payload.get("page_size") or 15)),
            "total": max(0, int(payload.get("total") or 0)),
            "next": payload.get("next"),
            "results": results,
            "games": [],
            "message": "",
            "nsfw_filtered": True,
        }

    async def get_gamebanana_mod(
        self, mod_id: str = "", include_nsfw: Any = False
    ) -> Dict[str, Any]:
        """GameBanana Mod 详情（含文件列表 / 截图 / 描述 / 作者 / 更新时间）。"""
        module = self._gamebanana_client_module()
        try:
            detail = await module.get_mod(
                mod_id,
                include_nsfw=self._gamebanana_include_nsfw(include_nsfw),
            )
        except Exception as exc:
            raise ValueError(self._gamebanana_error_text(exc)) from exc
        mod = dict(detail) if isinstance(detail, Mapping) else {}
        files = [
            dict(item) for item in (mod.get("files") or []) if isinstance(item, Mapping)
        ]
        return {
            "mod_id": max(0, int(mod.get("id") or 0)),
            "name": str(mod.get("name") or ""),
            "game": self._gamebanana_game_option(mod.get("game") or {})
            or {
                "id": int(mod.get("game_id") or 0),
                "name": str(mod.get("game_name") or ""),
            },
            "page_url": str(mod.get("page_url") or ""),
            "mod": mod,
            "files": files,
            "warnings": [],
        }

    @staticmethod
    def _gamebanana_include_nsfw(value: Any) -> bool:
        """``include_nsfw`` 归一化（默认 False，兼容前端传字符串）。"""
        if isinstance(value, bool):
            return value
        if value is None:
            return False
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        return text in {"1", "true", "yes", "on", "y"}

    @staticmethod
    def _gamebanana_apply_install_source(
        result: Dict[str, Any],
        resolved: Mapping[str, Any],
        game_root: str,
    ) -> Dict[str, Any]:
        """把 GameBanana 来源摘要合并进 URL 安装结果（保持既有字段形状）。"""
        source_info = {
            "source": "gamebanana",
            "kind": "gamebanana",
            "page_url": str(resolved.get("page_url") or "").strip(),
            "mod_id": int(resolved.get("mod_id") or 0),
            "mod_name": str(resolved.get("name") or "").strip(),
            "game_id": int(resolved.get("game_id") or 0),
            "game_name": str(resolved.get("game_name") or "").strip(),
            "file_id": int(resolved.get("file_id") or 0),
            "filename": str(resolved.get("filename") or "").strip(),
            "size_bytes": int(resolved.get("size_bytes") or 0),
            "download_url": str(resolved.get("download_url") or "").strip(),
        }
        existing = result.get("source")
        merged_source = dict(existing) if isinstance(existing, Mapping) else {}
        merged_source.update(
            {
                "source": "gamebanana",
                "kind": "gamebanana",
                "page_url": source_info["page_url"]
                or str(merged_source.get("page_url") or ""),
                "game": source_info["game_name"],
                "name": source_info["mod_name"],
                "version": str(merged_source.get("version") or ""),
                "file_id": source_info["file_id"],
                "filename": source_info["filename"],
                "download_url": source_info["download_url"],
            }
        )
        result["source"] = merged_source
        result["gamebanana"] = source_info
        if not result.get("game_root"):
            result["game_root"] = game_root
        return result

    async def install_gamebanana_mod(
        self,
        game_id: str = "",
        mod_id: str = "",
        file_id: Any = "",
        include_nsfw: Any = False,
    ) -> Dict[str, Any]:
        """解析 GameBanana 文件 → 下载 → 复用现有 URL 安装链路装到指定游戏。

        返回在 URL 安装结果上追加：``ok`` / ``source``（``kind=gamebanana``，
        含 page_url / 文件名 / 文件大小 / Mod 名称 / 游戏名称）/ ``gamebanana``
        来源摘要；``file_id`` 为空时自动挑选可安装文件（优先 clean、未归档、
        体积合理、zip/7z/rar）。
        """
        record, target, game_root = self._require_installed_game_record(game_id)
        del record
        module = self._gamebanana_client_module()
        selected_file = str(file_id or "").strip()
        try:
            resolved = await module.resolve_download(
                mod_id,
                file_id=selected_file or None,
            )
        except Exception as exc:
            raise ValueError(self._gamebanana_error_text(exc)) from exc
        payload = dict(resolved) if isinstance(resolved, Mapping) else {}
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("GameBanana 未返回可用的下载地址")
        try:
            result = await self.install_game_mod_from_url(target, download_url)
        except Exception as exc:
            raise ValueError(
                "从 GameBanana 安装 Mod 失败：" + self._gamebanana_error_text(exc)
            ) from exc
        data: Dict[str, Any] = dict(result) if isinstance(result, Mapping) else {}
        self._gamebanana_apply_install_source(data, payload, game_root)
        # 把 GameBanana 来源标识（mod_id / file_id / page_url）持久化到 metadata
        # sidecar，供已安装列表展示来源与「检查 Mod 更新」按原来源查询。
        self._persist_mod_install_source(target, data)
        data["ok"] = True
        data["game_id"] = target
        data["mod_id"] = int(payload.get("mod_id") or 0)
        data["file"] = {
            "file_id": int(payload.get("file_id") or 0),
            "filename": str(payload.get("filename") or ""),
            "size_bytes": int(payload.get("size_bytes") or 0),
            "analysis_state": str(payload.get("analysis_state") or ""),
            "analysis_clean": bool(payload.get("analysis_clean")),
            "download_url": download_url,
        }
        warnings: List[str] = []
        for item in [
            *(data.get("warnings") or []),
            *(payload.get("warnings") or []),
        ]:
            text = str(item or "").strip()
            if text and text not in warnings:
                warnings.append(text)
        data["warnings"] = warnings
        if not str(data.get("message") or "").strip():
            mod_name = str(payload.get("name") or "").strip()
            data["message"] = (
                f"已从 GameBanana 安装 Mod「{mod_name}」"
                if mod_name
                else "已从 GameBanana 安装 Mod"
            )
        return data
