"""Steam 创意工坊原生浏览编排（Key 管理 / AppID 解析 / 列表 / 详情 / 网页降级）。

与 ``nexus_flow.py`` / ``gamebanana_flow.py`` 并列的独立 mixin：

- 网络能力全部在 ``steam_workshop_client``（纯 async + aiohttp，只访问
  ``api.steampowered.com`` 与 ``steamcommunity.com`` 页面 / ``steamusercontent``
  图片 CDN）；
- **不做游戏文件覆盖安装**：本 flow 只提供浏览与跳转，订阅 / 下载交给 Steam
  客户端（UI 用 :func:`openExternalUrl` 打开工坊网页，由 Steam 客户端接管）；
- **API Key 安全**：只保存在插件设置目录 ``steam_workshop.json``（0600、原子写、
  拒绝符号链接），不写日志、不随 RPC 返回；状态接口只返回是否配置与尾号后 4 位；
- AppID 解析顺序：显式 appid（前端目录条目的 ``steam_appid``）→ 目录条目
  ``steam_appid`` → 安装记录 ``raw.steam_appid`` / ``steam_app_id``；仍拿不到时
  返回 ``needs_appid=True`` + 工坊网页搜索地址 + 本地目录候选 AppID 提示；
- 不反向 import ``tianyi_service``，只依赖 self 与叶子模块。
"""

from __future__ import annotations

import hashlib
import importlib
import json
import os
import re
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple

__all__ = [
    "SteamWorkshopFlowMixin",
    "STEAM_WORKSHOP_CONFIG_FILENAME",
    "STEAM_WORKSHOP_MAX_APPID_CANDIDATES",
]

STEAM_WORKSHOP_CONFIG_FILENAME = "steam_workshop.json"
"""插件设置目录下的 Steam Web API Key 文件名（0600）。"""

STEAM_WORKSHOP_CONFIG_MAX_BYTES = 64 * 1024
"""读取凭据文件的大小上限（防御异常大文件）。"""

STEAM_WORKSHOP_STATUS_CACHE_TTL_SECONDS = 300
"""Key 校验结果进程内缓存 TTL（秒），避免每次打开面板都请求远端。"""

STEAM_WORKSHOP_MAX_APPID_CANDIDATES = 10
"""拿不到 AppID 时返回给前端的本地目录候选 AppID 上限。"""

_STEAM_TITLE_SPLIT_RE = re.compile(r"[^0-9a-z\u3400-\u9fff]+")
_STEAM_APPID_KEYS = ("steam_appid", "steam_app_id", "appid", "app_id")
_STEAM_RECORD_RAW_ATTRS = ("raw", "extra", "data", "metadata")


class SteamWorkshopFlowMixin:
    """Steam 创意工坊 RPC 背后的服务方法。"""

    @classmethod
    def _steam_workshop_client_module(cls) -> Any:
        """创意工坊客户端（steam_workshop_client：纯 async + aiohttp）。"""
        try:
            return importlib.import_module("steam_workshop_client")
        except Exception as exc:
            raise ValueError("Steam 创意工坊核心模块不可用") from exc

    @staticmethod
    def _steam_workshop_error_text(exc: BaseException) -> str:
        """把客户端异常转成可展示中文（空消息用兜底文案）。"""
        text = str(exc or "").strip()
        return text or "Steam 创意工坊请求失败"

    @staticmethod
    def _steam_workshop_first_int(*values: Any) -> int:
        """按顺序取第一个可解析的正整数（0 表示没有）。"""
        for value in values:
            if value in (None, ""):
                continue
            try:
                number = int(str(value).strip())
            except (TypeError, ValueError):
                continue
            if number > 0:
                return number
        return 0

    # ------------------------------------------------------------------
    # 凭据存储（插件设置目录 steam_workshop.json，0600）
    # ------------------------------------------------------------------

    def _steam_workshop_settings_dir(self) -> str:
        """凭据目录：插件设置目录 > state 根目录 > 插件目录下 ``.tmp``。

        测试可通过实例属性 ``steam_workshop_settings_dir_override`` 重定向。
        """
        override = str(
            getattr(self, "steam_workshop_settings_dir_override", "") or ""
        ).strip()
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

    def _steam_workshop_config_path(self) -> str:
        return os.path.join(
            self._steam_workshop_settings_dir(), STEAM_WORKSHOP_CONFIG_FILENAME
        )

    def _load_steam_workshop_config(self) -> Dict[str, Any]:
        """读取凭据文件；缺失 / 损坏 / 符号链接 / 超大一律按未配置处理。"""
        path = self._steam_workshop_config_path()
        try:
            if os.path.islink(path):
                return {}
            if not os.path.isfile(path):
                return {}
            if os.path.getsize(path) > STEAM_WORKSHOP_CONFIG_MAX_BYTES:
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
        try:
            probe_appid = max(0, int(payload.get("probe_appid") or 0))
        except (TypeError, ValueError):
            probe_appid = 0
        try:
            saved_at = max(0, int(payload.get("saved_at") or 0))
        except (TypeError, ValueError):
            saved_at = 0
        return {
            "api_key": api_key,
            "probe_appid": probe_appid,
            "saved_at": saved_at,
        }

    def _save_steam_workshop_config(self, api_key: str, probe_appid: Any = 0) -> None:
        """原子写入凭据（同目录临时文件 + fsync + os.replace + 0600）。

        任何失败都只抛通用错误，绝不把 API Key 拼进异常消息。
        """
        directory = self._steam_workshop_settings_dir()
        path = self._steam_workshop_config_path()
        payload = {
            "api_key": str(api_key or ""),
            "probe_appid": max(0, int(probe_appid or 0)),
            "saved_at": int(time.time()),
        }
        try:
            os.makedirs(directory, exist_ok=True)
            try:
                os.chmod(directory, 0o700)
            except OSError:
                pass
            fd, temp_path = tempfile.mkstemp(
                prefix=".steam_workshop_", suffix=".json", dir=directory
            )
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    json.dump(
                        payload,
                        handle,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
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
            raise ValueError(
                "保存 Steam Web API Key 失败（写入插件设置目录失败）"
            ) from exc

    def _clear_steam_workshop_config(self) -> bool:
        """删除凭据文件；返回是否实际删除。"""
        path = self._steam_workshop_config_path()
        try:
            os.unlink(path)
            return True
        except OSError:
            return False

    def _steam_workshop_api_key(self) -> str:
        """读取已配置的 API Key；未配置 / 非法时抛可展示错误。"""
        config = self._load_steam_workshop_config()
        key = str(config.get("api_key") or "").strip()
        if not key:
            raise ValueError(
                "尚未配置 Steam Web API Key，请先在工坊面板中申请并填写"
            )
        return key

    def _steam_workshop_api_key_optional(self) -> str:
        """读取已配置的 API Key；未配置返回空串（列表降级网页搜索用）。"""
        try:
            return str(
                self._load_steam_workshop_config().get("api_key") or ""
            ).strip()
        except Exception:
            return ""

    @staticmethod
    def _steam_workshop_key_tail(api_key: Any) -> str:
        """Key 尾号后 4 位（状态接口只展示这一段，绝不回传完整 Key）。"""
        text = str(api_key or "").strip()
        if len(text) <= 4:
            return "****"
        return text[-4:]

    # ------------------------------------------------------------------
    # Key 校验（带进程内 TTL 缓存）
    # ------------------------------------------------------------------

    def _steam_workshop_validation_cache_get(
        self, api_key: str, appid: int
    ) -> Optional[Dict[str, Any]]:
        """取 Key 校验缓存（只存摘要，不存明文 Key）。"""
        cache = getattr(self, "_steam_workshop_validation_cache_state", None)
        if not isinstance(cache, Mapping):
            return None
        digest = hashlib.sha256(
            f"{int(appid or 0)}:{api_key}".encode("utf-8")
        ).hexdigest()
        if cache.get("digest") != digest:
            return None
        try:
            expires_at = float(cache.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if time.monotonic() >= expires_at:
            return None
        result = cache.get("result")
        return dict(result) if isinstance(result, Mapping) else None

    def _steam_workshop_validation_cache_put(
        self, api_key: str, appid: int, result: Mapping[str, Any]
    ) -> None:
        digest = hashlib.sha256(
            f"{int(appid or 0)}:{api_key}".encode("utf-8")
        ).hexdigest()
        self._steam_workshop_validation_cache_state = {
            "digest": digest,
            "expires_at": time.monotonic()
            + max(1, int(STEAM_WORKSHOP_STATUS_CACHE_TTL_SECONDS)),
            "result": {
                key: value
                for key, value in result.items()
                if key != "api_key"
            },
        }

    def _steam_workshop_validation_cache_clear(self) -> None:
        self._steam_workshop_validation_cache_state = None

    async def _steam_workshop_validate_key(
        self, api_key: str, appid: Any = None, *, force: bool = False
    ) -> Dict[str, Any]:
        """校验 Key（带进程内 TTL 缓存）；网络异常转 ValueError。"""
        module = self._steam_workshop_client_module()
        try:
            probe_appid = (
                int(str(appid).strip())
                if appid not in (None, "")
                else int(getattr(module, "DEFAULT_PROBE_APPID", 0) or 0)
            )
        except (TypeError, ValueError):
            probe_appid = int(getattr(module, "DEFAULT_PROBE_APPID", 0) or 0)
        if probe_appid <= 0:
            probe_appid = int(getattr(module, "DEFAULT_PROBE_APPID", 0) or 0)
        if not force:
            cached = self._steam_workshop_validation_cache_get(api_key, probe_appid)
            if cached is not None:
                return cached
        try:
            result = await module.validate_key(api_key, probe_appid)
        except Exception as exc:
            raise ValueError(
                "校验 Steam Web API Key 失败："
                + self._steam_workshop_error_text(exc)
            ) from exc
        payload = dict(result) if isinstance(result, Mapping) else {}
        payload.setdefault("appid", probe_appid)
        self._steam_workshop_validation_cache_put(api_key, probe_appid, payload)
        return payload

    # ------------------------------------------------------------------
    # AppID 解析 / 候选
    # ------------------------------------------------------------------

    def _steam_workshop_appid_from_mapping(self, value: Any) -> int:
        """从任意 mapping / 记录里按常见字段名取 AppID。"""
        if not isinstance(value, Mapping):
            return 0
        return self._steam_workshop_first_int(
            *(value.get(key) for key in _STEAM_APPID_KEYS)
        )

    def _steam_workshop_record_raw_appid(self, record: Any) -> int:
        """安装记录可能的 ``raw.steam_appid`` 等兼容字段。"""
        for attr in _STEAM_RECORD_RAW_ATTRS:
            raw = getattr(record, attr, None)
            appid = self._steam_workshop_appid_from_mapping(raw)
            if appid > 0:
                return appid
        return 0

    def _steam_workshop_resolve_appid(
        self, appid: Any = None, game_id: str = ""
    ) -> Tuple[int, str]:
        """解析真实 Steam AppID，返回 ``(appid, source)``。

        source 取值：``explicit``（前端显式传入）/ ``catalog``（游戏目录条目
        ``steam_appid``）/ ``record_raw``（安装记录 raw.steam_appid）/
        ``record``（安装记录 steam_app_id）/ ``missing``。
        """
        module = self._steam_workshop_client_module()
        text = str(appid or "").strip()
        if text:
            try:
                return int(module.normalize_appid(text)), "explicit"
            except Exception as exc:
                raise ValueError(
                    "Steam AppID 不合法：" + self._steam_workshop_error_text(exc)
                ) from exc
        target = str(game_id or "").strip()
        if not target:
            return 0, "missing"
        try:
            target = self._mod_path_component(target, "game_id")
        except Exception:
            return 0, "missing"
        try:
            entry = self._catalog_entry_for_game(target)
        except Exception:
            entry = None
        if entry is not None:
            catalog_appid = self._steam_workshop_first_int(
                getattr(entry, "steam_appid", 0)
            )
            if catalog_appid > 0:
                return catalog_appid, "catalog"
        try:
            record = self._find_installed_record(game_id=target)
        except Exception:
            record = None
        if record is None:
            return 0, "missing"
        raw_appid = self._steam_workshop_record_raw_appid(record)
        if raw_appid > 0:
            return raw_appid, "record_raw"
        record_appid = self._steam_workshop_first_int(
            getattr(record, "steam_app_id", 0)
        )
        if record_appid > 0:
            return record_appid, "record"
        return 0, "missing"

    def _steam_workshop_appid_candidates(self, game_title: str) -> List[Dict[str, Any]]:
        """按游戏名在本地游戏目录里找带 steam_appid 的候选条目（离线提示用）。"""
        title = str(game_title or "").strip()
        if not title:
            return []
        tokens = [
            token
            for token in _STEAM_TITLE_SPLIT_RE.split(title.casefold())
            if len(token) >= 2
        ]
        if not tokens:
            return []
        catalog = getattr(self, "catalog", None)
        entries = getattr(catalog, "entries", None)
        if not entries:
            return []
        best: Dict[int, Dict[str, Any]] = {}
        for entry in entries:
            appid = self._steam_workshop_first_int(
                getattr(entry, "steam_appid", 0)
            )
            if appid <= 0:
                continue
            name = str(getattr(entry, "title", "") or "").strip()
            if not name:
                continue
            haystack = name.casefold()
            score = sum(1 for token in tokens if token in haystack)
            if score <= 0:
                continue
            current = best.get(appid)
            if current is None or score > int(current.get("score") or 0):
                best[appid] = {
                    "appid": appid,
                    "title": name[:200],
                    "score": score,
                }
        candidates = sorted(
            best.values(),
            key=lambda item: (-int(item.get("score") or 0), item["title"]),
        )
        return candidates[:STEAM_WORKSHOP_MAX_APPID_CANDIDATES]

    # ------------------------------------------------------------------
    # RPC：状态 / Key 管理
    # ------------------------------------------------------------------

    async def get_steam_workshop_status(self, appid: Any = None) -> Dict[str, Any]:
        """Steam 工坊配置状态：``{configured, valid, appid, key_tail, error, message}``。

        绝不返回完整 API Key；未配置时 ``configured=False`` 且不发起网络请求。
        """
        module = self._steam_workshop_client_module()
        config = self._load_steam_workshop_config()
        api_key = str(config.get("api_key") or "").strip()
        probe_appid = self._steam_workshop_first_int(
            appid,
            config.get("probe_appid"),
            getattr(module, "DEFAULT_PROBE_APPID", 0),
        )
        if not api_key:
            return {
                "configured": False,
                "valid": False,
                "appid": probe_appid,
                "key_tail": "",
                "error": "",
                "message": "",
            }
        try:
            validation = await self._steam_workshop_validate_key(
                api_key, probe_appid
            )
        except ValueError as exc:
            return {
                "configured": True,
                "valid": False,
                "appid": probe_appid,
                "key_tail": self._steam_workshop_key_tail(api_key),
                "error": self._steam_workshop_error_text(exc),
                "message": "",
            }
        valid = bool(validation.get("valid"))
        return {
            "configured": True,
            "valid": valid,
            "appid": probe_appid,
            "key_tail": self._steam_workshop_key_tail(api_key),
            "error": ""
            if valid
            else str(validation.get("error") or "Steam Web API Key 无效"),
            "message": "",
        }

    async def set_steam_workshop_key(
        self, api_key: Any = "", appid: Any = None
    ) -> Dict[str, Any]:
        """校验并保存 Steam Web API Key；返回状态（不含 Key，只有尾号后 4 位）。"""
        module = self._steam_workshop_client_module()
        raw = str(api_key or "").strip()
        try:
            key = module.normalize_api_key(raw)
        except Exception as exc:
            raise ValueError(self._steam_workshop_error_text(exc)) from exc
        probe_appid = self._steam_workshop_first_int(
            appid, module.DEFAULT_PROBE_APPID
        )
        try:
            validation = await module.validate_key(key, probe_appid)
        except Exception as exc:
            raise ValueError(
                "校验 Steam Web API Key 失败："
                + self._steam_workshop_error_text(exc)
            ) from exc
        payload = dict(validation) if isinstance(validation, Mapping) else {}
        if not payload.get("valid"):
            raise ValueError(str(payload.get("error") or "Steam Web API Key 无效"))
        self._save_steam_workshop_config(key, probe_appid)
        self._steam_workshop_validation_cache_put(key, probe_appid, payload)
        return {
            "configured": True,
            "valid": True,
            "appid": probe_appid,
            "key_tail": self._steam_workshop_key_tail(key),
            "error": "",
            "message": "Steam Web API Key 已保存",
        }

    async def clear_steam_workshop_key(self) -> Dict[str, Any]:
        """清除本机保存的 Steam Web API Key。"""
        removed = self._clear_steam_workshop_config()
        self._steam_workshop_validation_cache_clear()
        return {
            "configured": False,
            "valid": False,
            "appid": 0,
            "key_tail": "",
            "error": "",
            "message": "已清除 Steam Web API Key"
            if removed
            else "未配置 Steam Web API Key",
        }

    # ------------------------------------------------------------------
    # RPC：列表 / 详情
    # ------------------------------------------------------------------

    def _steam_workshop_search_url(
        self, appid: int, query: str, game_title: str
    ) -> str:
        """网页降级地址：有 AppID 按 AppID + 关键词，否则按游戏名搜索。"""
        module = self._steam_workshop_client_module()
        if appid > 0:
            return module.workshop_browse_url(appid, query or "")
        return module.workshop_search_url(game_title or query or "")

    async def list_steam_workshop(
        self,
        appid: Any = None,
        game_id: Any = "",
        game_title: Any = "",
        query: Any = "",
        page: Any = 1,
    ) -> Dict[str, Any]:
        """浏览 Steam 创意工坊条目（原生 API；无 Key / 无 AppID 时网页降级）。

        返回字段：``appid`` / ``appid_source`` / ``needs_appid`` / ``needs_key`` /
        ``query`` / ``page`` / ``page_size`` / ``total`` / ``next`` / ``results`` /
        ``search_url`` / ``appid_candidates`` / ``message``。不做任何安装。
        """
        module = self._steam_workshop_client_module()
        target_game_id = str(game_id or "").strip()[:128]
        title = str(game_title or "").strip()[:200]
        try:
            query_text = module.normalize_query(query)
            page_value = module.normalize_page(page)
        except Exception as exc:
            raise ValueError(self._steam_workshop_error_text(exc)) from exc
        resolved_appid, appid_source = self._steam_workshop_resolve_appid(
            appid, target_game_id
        )
        appid_candidates = (
            self._steam_workshop_appid_candidates(title)
            if resolved_appid <= 0
            else []
        )
        base: Dict[str, Any] = {
            "game_id": target_game_id,
            "game_title": title,
            "appid": resolved_appid,
            "appid_source": appid_source,
            "query": query_text,
            "page": page_value,
            "page_size": int(getattr(module, "PAGE_SIZE", 20) or 20),
            "total": 0,
            "next": None,
            "results": [],
            "needs_appid": False,
            "needs_key": False,
            "appid_candidates": appid_candidates,
            "search_url": self._steam_workshop_search_url(
                resolved_appid, query_text, title
            ),
            "message": "",
        }
        if resolved_appid <= 0:
            base["needs_appid"] = True
            base["message"] = (
                "未获取到 Steam AppID，可用工坊网页搜索，或在下方手动输入 AppID"
            )
            return base
        key = self._steam_workshop_api_key_optional()
        if not key:
            base["needs_key"] = True
            base["message"] = (
                "尚未配置 Steam Web API Key，可先打开工坊网页浏览"
            )
            return base
        try:
            listed = await module.list_files(
                resolved_appid, query_text, page_value, key
            )
        except Exception as exc:
            raise ValueError(self._steam_workshop_error_text(exc)) from exc
        payload = dict(listed) if isinstance(listed, Mapping) else {}
        results = [
            dict(item)
            for item in (payload.get("results") or [])
            if isinstance(item, Mapping)
        ]
        raw_next = payload.get("next")
        try:
            next_page = max(1, int(raw_next)) if raw_next is not None else None
        except (TypeError, ValueError):
            next_page = None
        base.update(
            {
                "page": max(1, int(payload.get("page") or page_value)),
                "page_size": max(
                    1, int(payload.get("page_size") or base["page_size"])
                ),
                "total": max(0, int(payload.get("total") or 0)),
                "next": next_page,
                "results": results,
            }
        )
        return base

    async def get_steam_workshop_item(self, item_id: Any = "") -> Dict[str, Any]:
        """读取 Steam 工坊条目详情（无需 Key），返回 ``page_url`` / ``steam_url``。

        订阅 / 下载由 Steam 客户端处理；本方法只做展示，不安装任何文件。
        """
        module = self._steam_workshop_client_module()
        try:
            file_id = module.normalize_file_id(item_id)
        except Exception as exc:
            raise ValueError(self._steam_workshop_error_text(exc)) from exc
        try:
            details = await module.get_details([file_id])
        except Exception as exc:
            raise ValueError(self._steam_workshop_error_text(exc)) from exc
        items = [item for item in details if isinstance(item, Mapping)]
        item = next(
            (
                dict(entry)
                for entry in items
                if int(entry.get("publishedfileid") or 0) == file_id
            ),
            None,
        )
        if item is None:
            raise ValueError("未找到该 Steam 工坊条目（可能已删除或不可见）")
        result_code = int(item.get("result") or 0)
        if result_code not in (0, 1):
            raise ValueError(
                f"该 Steam 工坊条目不存在或已下架（result={result_code}）"
            )
        warnings: List[str] = []
        if item.get("banned"):
            warnings.append("该条目已被 Steam 标记为封禁，可能无法订阅")
        if item.get("is_collection"):
            warnings.append("这是创意工坊合集，订阅后由 Steam 客户端安装其中条目")
        if item.get("file_size", 0) <= 0:
            warnings.append("Steam 未返回文件大小，订阅后以客户端下载为准")
        item["item_id"] = file_id
        item["page_url"] = str(
            item.get("page_url") or module.workshop_page_url(file_id)
        )
        item["steam_url"] = str(
            item.get("steam_url") or module.steam_client_url(file_id)
        )
        item["warnings"] = warnings
        item["message"] = ""
        return item
