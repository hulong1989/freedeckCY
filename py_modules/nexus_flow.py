"""Nexus Mods（N 网）市场编排（API Key / 游戏匹配 / 列表 / 详情 / 安装）。

与 ``thunderstore_flow.py`` / ``gamebanana_flow.py`` 并列的独立 mixin：

- 网络能力全部在 ``nexus_client``（纯 async + aiohttp，只访问
  ``api.nexusmods.com`` 与 ``*.nexusmods.com`` / ``*.nexus-cdn.com``）；
- 这里只做编排、凭据落盘与结果归一化；真正的 Mod 落盘安装复用
  :meth:`ModInstallFlowMixin.install_game_mod_from_url`，URL 校验、下载、
  解压、元数据与回滚语义与「从链接安装」完全一致；
- **API Key 安全**：只保存在插件设置目录 ``nexus.json``（0600、原子写），
  不写日志、不随 RPC 返回；状态接口只返回是否配置与尾号后 4 位；
- 不反向 import ``tianyi_service``，只依赖 self 与叶子模块。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import json
import os
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional

__all__ = ["NexusFlowMixin", "NEXUS_CONFIG_FILENAME"]

NEXUS_CONFIG_FILENAME = "nexus.json"
"""插件设置目录下的 N 网凭据文件名（0600）。"""

NEXUS_CONFIG_MAX_BYTES = 64 * 1024
"""读取凭据文件的大小上限（防御异常大文件）。"""

NEXUS_STATUS_CACHE_TTL_SECONDS = 300
"""Key 校验结果进程内缓存 TTL（秒），避免每次打开面板都请求远端。"""

NEXUS_MAX_CANDIDATE_GAMES = 30
"""匹配候选游戏上限（客户端已限制，这里再做一层防御）。"""

NEXUS_UPDATED_PAGE_SIZE = 20
"""「最近更新」本地分页每页条数（接口一次返回整个周期）。"""

NEXUS_ENRICH_CONCURRENCY = 5
"""「最近更新」补全详情时的并发上限。"""

NEXUS_SUPPORTED_MODES = ("latest", "trending", "updated")

_NEXUS_MODE_ALIASES = {
    "latest": "latest",
    "new": "latest",
    "newest": "latest",
    "latest_added": "latest",
    "trending": "trending",
    "hot": "trending",
    "popular": "trending",
    "updated": "updated",
    "update": "updated",
    "recent": "updated",
}


class NexusFlowMixin:
    """N 网市场 RPC 背后的服务方法。"""

    @classmethod
    def _nexus_client_module(cls) -> Any:
        """N 网客户端（nexus_client：纯 async + aiohttp）。"""
        try:
            return importlib.import_module("nexus_client")
        except Exception as exc:
            raise ValueError("N 网市场核心模块不可用") from exc

    @staticmethod
    def _nexus_error_text(exc: BaseException) -> str:
        """把 N 网客户端异常转成可展示中文（空消息用兜底文案）。"""
        text = str(exc or "").strip()
        return text or "N 网请求失败"

    # ------------------------------------------------------------------
    # 凭据存储（插件设置目录 nexus.json，0600）
    # ------------------------------------------------------------------

    def _nexus_settings_dir(self) -> str:
        """凭据目录：插件设置目录 > state 根目录 > 插件目录下 ``.tmp``。

        测试可通过实例属性 ``nexus_settings_dir_override`` 重定向到临时目录。
        """
        override = str(getattr(self, "nexus_settings_dir_override", "") or "").strip()
        if override:
            return os.path.abspath(os.path.expanduser(override))
        raw = ""
        try:  # Decky 运行时；测试用 fake decky 模块
            import decky

            raw = str(getattr(decky, "DECKY_PLUGIN_SETTINGS_DIR", "") or "").strip()
        except Exception:
            raw = ""
        if raw:
            return os.path.abspath(os.path.expanduser(raw))
        state_root = ""
        try:
            state_root = str(self._feature_state_root() or "").strip()
        except Exception:
            state_root = ""
        if state_root:
            return os.path.abspath(os.path.expanduser(state_root))
        plugin_dir = str(getattr(self, "plugin_dir", "") or "").strip()
        if not plugin_dir:
            try:
                import config

                plugin_dir = str(getattr(config, "DECKY_SEND_DIR", "") or "").strip()
            except Exception:
                plugin_dir = os.getcwd()
        return os.path.abspath(os.path.join(os.path.expanduser(plugin_dir), ".tmp"))

    def _nexus_config_path(self) -> str:
        return os.path.join(self._nexus_settings_dir(), NEXUS_CONFIG_FILENAME)

    def _load_nexus_config(self) -> Dict[str, Any]:
        """读取凭据文件；缺失 / 损坏 / 符号链接 / 超大一律按未配置处理。"""
        path = self._nexus_config_path()
        try:
            if os.path.islink(path):
                return {}
            if not os.path.isfile(path):
                return {}
            if os.path.getsize(path) > NEXUS_CONFIG_MAX_BYTES:
                return {}
            with open(path, "r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except Exception:
            return {}
        if not isinstance(payload, Mapping):
            return {}
        api_key = str(payload.get("api_key") or "").strip()
        if not api_key:
            return {}
        user = payload.get("user")
        return {
            "api_key": api_key,
            "user": dict(user) if isinstance(user, Mapping) else {},
            "saved_at": max(0, int(payload.get("saved_at") or 0)),
        }

    def _save_nexus_config(self, api_key: str, user: Optional[Mapping[str, Any]] = None) -> None:
        """原子写入凭据（同目录临时文件 + fsync + os.replace + 0600）。

        任何失败都只抛通用错误，绝不把 API Key 拼进异常消息。
        """
        directory = self._nexus_settings_dir()
        path = self._nexus_config_path()
        payload = {
            "api_key": str(api_key or ""),
            "user": self._nexus_user_view(user or {}),
            "saved_at": int(time.time()),
        }
        try:
            os.makedirs(directory, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
            fd, temp_path = tempfile.mkstemp(
                prefix=".nexus_", suffix=".json", dir=directory
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                    handle.flush()
                    os.fsync(handle.fileno())
                try:
                    os.chmod(temp_path, 0o600)
                except OSError:
                    pass
                os.replace(temp_path, path)
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
            finally:
                try:
                    if os.path.isfile(temp_path):
                        os.unlink(temp_path)
                except OSError:
                    pass
        except Exception as exc:
            raise ValueError("保存 N 网 API Key 失败（写入插件设置目录失败）") from exc

    def _clear_nexus_config(self) -> bool:
        """删除凭据文件；返回是否实际删除。"""
        path = self._nexus_config_path()
        try:
            os.unlink(path)
            return True
        except OSError:
            return False

    def _nexus_api_key(self) -> str:
        """读取已配置的 API Key；未配置 / 非法时抛可展示错误。"""
        config = self._load_nexus_config()
        key = str(config.get("api_key") or "").strip()
        if not key:
            raise ValueError("尚未配置 N 网 API Key，请先在 N 网面板中申请并填写")
        return key

    @staticmethod
    def _nexus_key_tail(api_key: Any) -> str:
        """Key 尾号后 4 位（状态接口只展示这一段，绝不回传完整 Key）。"""
        text = str(api_key or "").strip()
        if len(text) <= 4:
            return "****"
        return text[-4:]

    @staticmethod
    def _nexus_user_view(user: Any) -> Dict[str, Any]:
        """归一化可展示的用户信息（刻意不包含 email 等隐私字段）。"""
        source = user if isinstance(user, Mapping) else {}
        try:
            user_id = max(0, int(source.get("user_id") or 0))
        except (TypeError, ValueError):
            user_id = 0
        profile_url = str(source.get("profile_url") or "").strip()
        if not profile_url.startswith("https://"):
            profile_url = ""
        return {
            "user_id": user_id,
            "name": str(source.get("name") or "").strip()[:100],
            "profile_url": profile_url[:512],
            "is_premium": bool(source.get("is_premium")),
            "is_supporter": bool(source.get("is_supporter")),
        }

    def _nexus_validation_cache_get(self, api_key: str) -> Optional[Dict[str, Any]]:
        """取 Key 校验缓存（只存摘要，不存明文 Key）。"""
        cache = getattr(self, "_nexus_validation_cache_state", None)
        if not isinstance(cache, Mapping):
            return None
        if cache.get("digest") != hashlib.sha256(api_key.encode("utf-8")).hexdigest():
            return None
        try:
            expires_at = float(cache.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if time.monotonic() >= expires_at:
            return None
        result = cache.get("result")
        return dict(result) if isinstance(result, Mapping) else None

    def _nexus_validation_cache_put(self, api_key: str, result: Mapping[str, Any]) -> None:
        self._nexus_validation_cache_state = {
            "digest": hashlib.sha256(api_key.encode("utf-8")).hexdigest(),
            "expires_at": time.monotonic() + max(1, int(NEXUS_STATUS_CACHE_TTL_SECONDS)),
            "result": dict(result),
        }

    def _nexus_validation_cache_clear(self) -> None:
        self._nexus_validation_cache_state = None

    async def _nexus_validate_key(
        self, api_key: str, *, force: bool = False
    ) -> Dict[str, Any]:
        """校验 Key（带进程内 TTL 缓存）；网络异常转 ValueError。"""
        if not force:
            cached = self._nexus_validation_cache_get(api_key)
            if cached is not None:
                return cached
        module = self._nexus_client_module()
        try:
            result = await module.validate_api_key(api_key)
        except Exception as exc:
            raise ValueError("校验 N 网 API Key 失败：" + self._nexus_error_text(exc)) from exc
        payload = dict(result) if isinstance(result, Mapping) else {}
        self._nexus_validation_cache_put(api_key, payload)
        return payload

    # ------------------------------------------------------------------
    # RPC：状态 / Key 管理
    # ------------------------------------------------------------------

    async def get_nexus_status(self) -> Dict[str, Any]:
        """N 网配置状态：``{configured, valid, user, games_count, key_tail, error}``。"""
        module = self._nexus_client_module()
        config = self._load_nexus_config()
        api_key = str(config.get("api_key") or "").strip()
        games_count = 0
        try:
            games_count = max(0, int(module.cached_games_count() or 0))
        except Exception:
            games_count = 0
        if not api_key:
            return {
                "configured": False,
                "valid": False,
                "user": {},
                "games_count": games_count,
                "key_tail": "",
                "error": "",
                "message": "",
            }
        cached_user = self._nexus_user_view(config.get("user") or {})
        try:
            validation = await self._nexus_validate_key(api_key)
        except ValueError as exc:
            return {
                "configured": True,
                "valid": False,
                "user": cached_user,
                "games_count": games_count,
                "key_tail": self._nexus_key_tail(api_key),
                "error": self._nexus_error_text(exc),
                "message": "",
            }
        valid = bool(validation.get("valid"))
        error = "" if valid else str(validation.get("error") or "N 网 API Key 无效")
        return {
            "configured": True,
            "valid": valid,
            "user": self._nexus_user_view(validation.get("user") or cached_user),
            "games_count": games_count,
            "key_tail": self._nexus_key_tail(api_key),
            "error": error,
            "message": "",
        }

    async def set_nexus_api_key(self, api_key: Any = "") -> Dict[str, Any]:
        """校验并保存 API Key；返回状态（不含 Key，只有尾号后 4 位）。"""
        module = self._nexus_client_module()
        raw = str(api_key or "").strip()
        try:
            key = module.normalize_api_key(raw)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        try:
            validation = await module.validate_api_key(key)
        except Exception as exc:
            raise ValueError("校验 N 网 API Key 失败：" + self._nexus_error_text(exc)) from exc
        payload = dict(validation) if isinstance(validation, Mapping) else {}
        if not payload.get("valid"):
            raise ValueError(str(payload.get("error") or "N 网 API Key 无效"))
        user = self._nexus_user_view(payload.get("user") or {})
        self._save_nexus_config(key, user)
        self._nexus_validation_cache_put(key, payload)
        # 换了 Key 之后强制刷新游戏列表（不同账号的可见游戏集合可能不同）。
        try:
            module.clear_cache()
        except Exception:
            pass
        return {
            "configured": True,
            "valid": True,
            "user": user,
            "games_count": 0,
            "key_tail": self._nexus_key_tail(key),
            "error": "",
            "message": "N 网 API Key 已保存",
        }

    async def clear_nexus_api_key(self) -> Dict[str, Any]:
        """清除本机保存的 API Key。"""
        removed = self._clear_nexus_config()
        self._nexus_validation_cache_clear()
        try:
            self._nexus_client_module().clear_cache()
        except Exception:
            pass
        return {
            "configured": False,
            "valid": False,
            "user": {},
            "games_count": 0,
            "key_tail": "",
            "error": "",
            "message": "已清除 N 网 API Key" if removed else "未配置 N 网 API Key",
        }

    # ------------------------------------------------------------------
    # RPC：游戏匹配 / 列表 / 详情
    # ------------------------------------------------------------------

    async def search_nexus_games(self, title: Any = "") -> Dict[str, Any]:
        """按游戏标题匹配 N 网游戏，返回 ``{match, candidates, ...}``。"""
        module = self._nexus_client_module()
        key = self._nexus_api_key()
        text = str(title or "").strip()
        if not text:
            raise ValueError("游戏标题为空，无法匹配 N 网游戏")
        try:
            payload = await module.search_games(text, key)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        data = dict(payload) if isinstance(payload, Mapping) else {}
        match = data.get("match") if isinstance(data.get("match"), Mapping) else {}
        candidates = [
            dict(item)
            for item in (data.get("candidates") or [])
            if isinstance(item, Mapping)
        ][:NEXUS_MAX_CANDIDATE_GAMES]
        return {
            "title": str(data.get("title") or text),
            "match": dict(match) if match else {},
            "candidates": candidates,
            "fallback_all": bool(data.get("fallback_all")),
            "games_count": max(0, int(data.get("games_count") or 0)),
            "search_url": str(data.get("search_url") or ""),
        }

    async def _nexus_enrich_entries(
        self,
        module: Any,
        api_key: str,
        game_domain: str,
        entries: List[Dict[str, Any]],
        warnings: List[str],
    ) -> List[Dict[str, Any]]:
        """为缺少名称的列表条目（最近更新）补全详情，失败保留占位条目。"""
        targets = [
            (index, entry)
            for index, entry in enumerate(entries)
            if entry.get("needs_detail") or not entry.get("name")
        ]
        if not targets:
            return entries
        semaphore = asyncio.Semaphore(NEXUS_ENRICH_CONCURRENCY)
        failed = 0

        async def _fill(index: int, entry: Dict[str, Any]) -> None:
            nonlocal failed
            mod_id = int(entry.get("mod_id") or 0)
            if mod_id <= 0:
                return
            async with semaphore:
                try:
                    detail = await module.get_mod(api_key, game_domain, mod_id)
                except Exception:
                    failed += 1
                    entry["detail_error"] = "详情读取失败"
                    return
            if not isinstance(detail, Mapping):
                failed += 1
                return
            merged = dict(entry)
            for field in (
                "name",
                "summary",
                "author",
                "version",
                "picture_url",
                "page_url",
                "downloads",
                "updated_time",
                "updated",
                "adult_content",
                "mod_id",
                "game_domain",
            ):
                value = detail.get(field)
                if value not in (None, "", 0, False) or field not in merged:
                    merged[field] = value
            merged["needs_detail"] = False
            entries[index] = merged

        await asyncio.gather(
            *(_fill(index, entry) for index, entry in targets), return_exceptions=True
        )
        if failed:
            warnings.append("部分 Mod 详情读取失败，列表信息可能不完整")
        return entries

    @staticmethod
    def _nexus_filter_results(
        results: List[Dict[str, Any]], query: str
    ) -> List[Dict[str, Any]]:
        """客户端关键词过滤（v1 没有全文搜索接口）。"""
        needle = str(query or "").strip().casefold()
        if not needle:
            return results
        filtered: List[Dict[str, Any]] = []
        for item in results:
            haystack = " ".join(
                str(item.get(field) or "")
                for field in ("name", "summary", "author", "version")
            ).casefold()
            if needle in haystack:
                filtered.append(item)
        return filtered

    async def list_nexus_mods(
        self,
        game_domain: Any = "",
        mode: Any = "latest",
        page: Any = 1,
        query: Any = "",
        period: Any = "1w",
    ) -> Dict[str, Any]:
        """列出 N 网 Mod（最新发布 / 热门 / 最近更新，支持关键词过滤与分页）。

        v1 没有全文搜索：关键词过滤在客户端对当前列表做包含匹配；同时返回
        ``search_url`` 供 UI 提供「在 N 网搜索」入口。
        """
        module = self._nexus_client_module()
        key = self._nexus_api_key()
        try:
            domain = module.normalize_game_domain(game_domain)
            page_value = module.normalize_page(page)
            query_text = module.normalize_query(query)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        mode_text = str(mode or "latest").strip().lower()
        mode_value = _NEXUS_MODE_ALIASES.get(mode_text)
        if not mode_value:
            raise ValueError(
                "不支持的 N 网列表模式（仅支持 latest / trending / updated）"
            )
        try:
            if mode_value == "latest":
                payload = await module.list_latest(key, domain, page=page_value)
            elif mode_value == "trending":
                payload = await module.list_trending(key, domain, page=page_value)
            else:
                payload = await module.list_updated(
                    key, domain, period=period, limit=module.MAX_UPDATED_ENTRIES
                )
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        data = dict(payload) if isinstance(payload, Mapping) else {}
        raw_results = [
            dict(item) for item in (data.get("results") or []) if isinstance(item, Mapping)
        ]
        warnings = [str(item) for item in (data.get("warnings") or []) if str(item).strip()]
        total: Optional[int] = None
        next_page: Optional[int] = None
        page_size = max(1, int(data.get("page_size") or module.PAGE_SIZE))
        if mode_value == "updated":
            page_size = NEXUS_UPDATED_PAGE_SIZE
            total = len(raw_results)
            start = (page_value - 1) * page_size
            window = [dict(item) for item in raw_results[start : start + page_size]]
            window = await self._nexus_enrich_entries(
                module, key, domain, window, warnings
            )
            results = self._nexus_filter_results(window, query_text)
            next_page = page_value + 1 if (start + page_size) < total else None
        else:
            # 列表接口通常已带名称 / 作者 / 下载量；若接口只返回 mod_id，则按需
            # 懒加载详情补全（与「最近更新」同一条补全路径）。
            if any(entry.get("needs_detail") for entry in raw_results):
                raw_results = await self._nexus_enrich_entries(
                    module, key, domain, raw_results, warnings
                )
            results = self._nexus_filter_results(raw_results, query_text)
            raw_total = data.get("total")
            try:
                total = max(0, int(raw_total)) if raw_total is not None else None
            except (TypeError, ValueError):
                total = None
            raw_next = data.get("next")
            try:
                next_page = max(1, int(raw_next)) if raw_next is not None else None
            except (TypeError, ValueError):
                next_page = None
        game = {}
        try:
            game = module.cached_game(domain)
        except Exception:
            game = {}
        return {
            "game_domain": domain,
            "game": dict(game) if isinstance(game, Mapping) else {},
            "mode": mode_value,
            "page": page_value,
            "page_size": page_size,
            "total": total,
            "next": next_page,
            "query": query_text,
            "results": results,
            "search_url": module.mod_search_url(domain, query_text),
            "warnings": warnings,
            "fallback": str(data.get("fallback") or ""),
            "filtered": bool(query_text),
            "message": "",
        }

    async def get_nexus_mod(self, game_domain: Any = "", mod_id: Any = "") -> Dict[str, Any]:
        """N 网 Mod 详情 + 文件列表（页面 / 图片 / 大小均来自已校验的客户端）。"""
        module = self._nexus_client_module()
        key = self._nexus_api_key()
        try:
            domain = module.normalize_game_domain(game_domain)
            mid = module.normalize_mod_id(mod_id)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        try:
            detail = await module.get_mod(key, domain, mid)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        data = dict(detail) if isinstance(detail, Mapping) else {}
        warnings: List[str] = []
        files: List[Dict[str, Any]] = []
        try:
            files = [
                dict(item)
                for item in (await module.get_files(key, domain, mid))
                if isinstance(item, Mapping)
            ]
        except Exception as exc:
            warnings.append("读取 N 网文件列表失败：" + self._nexus_error_text(exc))
        return {
            "game_domain": domain,
            "mod_id": mid,
            "name": str(data.get("name") or ""),
            "summary": str(data.get("summary") or ""),
            "description": str(data.get("description") or ""),
            "author": str(data.get("author") or ""),
            "uploaded_by": str(data.get("uploaded_by") or ""),
            "version": str(data.get("version") or ""),
            "updated_time": data.get("updated_time") or 0,
            "created_time": data.get("created_time") or 0,
            "adult_content": bool(data.get("adult_content")),
            "page_url": str(data.get("page_url") or module.nexus_mod_page_url(domain, mid)),
            "picture_url": str(data.get("picture_url") or ""),
            "downloads": max(0, int(data.get("downloads") or 0)),
            "unique_downloads": max(0, int(data.get("unique_downloads") or 0)),
            "endorsements": max(0, int(data.get("endorsements") or 0)),
            "category": str(data.get("category") or ""),
            "file_count": max(0, int(data.get("file_count") or 0)),
            "mod": data,
            "files": files,
            "search_url": module.mod_search_url(
                domain, str(data.get("name") or "")
            ),
            "warnings": warnings,
        }

    # ------------------------------------------------------------------
    # RPC：安装
    # ------------------------------------------------------------------

    @staticmethod
    def _nexus_apply_install_source(
        result: Dict[str, Any],
        resolved: Mapping[str, Any],
        game_root: str,
    ) -> Dict[str, Any]:
        """把 N 网来源摘要合并进 URL 安装结果（保持既有字段形状）。"""
        source_info = {
            "source": "nexus",
            "kind": "nexus",
            "page_url": str(resolved.get("page_url") or "").strip(),
            "game_domain": str(resolved.get("game_domain") or "").strip(),
            "mod_id": int(resolved.get("mod_id") or 0),
            "file_id": int(resolved.get("file_id") or 0),
            "filename": str(resolved.get("filename") or "").strip(),
            "size_bytes": int(resolved.get("size_bytes") or 0),
            "category_name": str(resolved.get("category_name") or "").strip(),
            "download_url": str(resolved.get("download_url") or "").strip(),
        }
        existing = result.get("source")
        merged_source = dict(existing) if isinstance(existing, Mapping) else {}
        merged_source.update(
            {
                "source": "nexus",
                "kind": "nexus",
                "page_url": source_info["page_url"]
                or str(merged_source.get("page_url") or ""),
                "game": source_info["game_domain"],
                "name": source_info["filename"],
                "version": str(merged_source.get("version") or ""),
                "file_id": source_info["file_id"],
                "filename": source_info["filename"],
                "download_url": source_info["download_url"],
            }
        )
        result["source"] = merged_source
        result["nexus"] = source_info
        if not result.get("game_root"):
            result["game_root"] = game_root
        return result

    async def install_nexus_mod(
        self,
        game_id: Any = "",
        game_domain: Any = "",
        mod_id: Any = "",
        file_id: Any = "",
    ) -> Dict[str, Any]:
        """解析 N 网文件直链 → 下载 → 复用现有 URL 安装链路装到指定游戏。

        - Premium：调用 ``download_link.json`` 拿到直链后走 URL 安装；
        - 非 Premium：返回 ``needs_premium=True`` + ``page_url``（不抛异常），
          UI 据此展示「打开 N 网页面」按钮；
        - 安装成功后返回在 URL 安装结果上追加 ``source`` / ``nexus`` 来源摘要。
        """
        _record, target, game_root = self._require_installed_game_record(game_id)
        module = self._nexus_client_module()
        key = self._nexus_api_key()
        try:
            domain = module.normalize_game_domain(game_domain)
            mid = module.normalize_mod_id(mod_id)
            requested_file_id = module.normalize_file_id(file_id)
        except Exception as exc:
            raise ValueError(self._nexus_error_text(exc)) from exc
        page_url = module.nexus_mod_page_url(domain, mid)
        try:
            resolved = await module.resolve_download(
                key, domain, mid, file_id=requested_file_id or None
            )
        except Exception as exc:
            if isinstance(exc, module.NexusPremiumRequired):
                return {
                    "ok": False,
                    "needs_premium": True,
                    "game_id": target,
                    "game_domain": domain,
                    "mod_id": mid,
                    "file_id": requested_file_id,
                    "page_url": str(getattr(exc, "page_url", "") or page_url),
                    "message": self._nexus_error_text(exc),
                }
            raise ValueError(self._nexus_error_text(exc)) from exc
        payload = dict(resolved) if isinstance(resolved, Mapping) else {}
        download_url = str(payload.get("download_url") or "").strip()
        if not download_url:
            raise ValueError("N 网未返回可用的下载地址")
        try:
            result = await self.install_game_mod_from_url(target, download_url)
        except Exception as exc:
            raise ValueError(
                "从 N 网安装 Mod 失败：" + self._nexus_error_text(exc)
            ) from exc
        data: Dict[str, Any] = dict(result) if isinstance(result, Mapping) else {}
        self._nexus_apply_install_source(data, payload, game_root)
        # 把 N 网来源标识（game_domain / mod_id / file_id）持久化到 metadata
        # sidecar，供已安装列表展示来源与「检查 Mod 更新」按原来源查询。
        self._persist_mod_install_source(target, data)
        data["ok"] = True
        data["needs_premium"] = False
        data["game_id"] = target
        data["mod_id"] = mid
        data["file"] = {
            "file_id": int(payload.get("file_id") or 0),
            "filename": str(payload.get("filename") or ""),
            "size_bytes": int(payload.get("size_bytes") or 0),
            "category_name": str(payload.get("category_name") or ""),
            "download_url": download_url,
        }
        warnings: List[str] = []
        for item in [*(data.get("warnings") or []), *(payload.get("warnings") or [])]:
            text = str(item or "").strip()
            if text and text not in warnings:
                warnings.append(text)
        data["warnings"] = warnings
        if not str(data.get("message") or "").strip():
            filename = str(payload.get("filename") or "").strip()
            data["message"] = (
                f"已从 N 网安装 Mod 文件「{filename}」"
                if filename
                else "已从 N 网安装 Mod"
            )
        return data
