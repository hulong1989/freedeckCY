"""Mods 域：已安装 Mod 的来源版本检查与一键更新（Thunderstore / GameBanana / Nexus）。

与 ``mods_flow.py`` / ``thunderstore_flow.py`` / ``gamebanana_flow.py`` /
``nexus_flow.py`` 并列的独立 mixin：

- 只读检查：遍历 ``list_game_mods`` 的最新结果，按每条安装记录里的来源标识
  （``source`` sidecar：Thunderstore ``namespace/name/version``、GameBanana
  ``mod_id/file_id``、Nexus ``game_domain/mod_id/file_id``）查询来源最新版本；
  单个来源失败只影响该条（``error`` 字段），不会中断其它条目；
- 一键更新：按原来源复用现有安装链路（``install_thunderstore_mod`` /
  ``install_gamebanana_mod`` / ``install_nexus_mod``），安装最新版本；
  同名旧版本会被覆盖（更新成功后清理同一来源的旧记录），成功后清空检查缓存；
- 结果进程内缓存 5 分钟（``MOD_UPDATE_CACHE_TTL_SECONDS``），并发查询受
  ``MOD_UPDATE_CHECK_MAX_CONCURRENCY`` 限制；不启动任何后台自动更新；
- 不反向 import ``tianyi_service``，只依赖 self 与叶子模块。
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
from typing import Any, Dict, List, Mapping, Optional, Tuple
from urllib.parse import unquote, urlparse

import config

__all__ = [
    "ModUpdateFlowMixin",
    "MOD_UPDATE_CACHE_TTL_SECONDS",
    "MOD_UPDATE_CHECK_MAX_CONCURRENCY",
    "MOD_UPDATE_ERROR_MAX_CHARS",
]

MOD_UPDATE_CACHE_TTL_SECONDS = 300.0
"""检查结果进程内缓存 TTL（秒）：同一游戏 + 同样已安装状态 5 分钟内不重复联网。"""

MOD_UPDATE_CHECK_MAX_CONCURRENCY = 4
"""单次检查里同时向来源发起的查询上限（避免一次点检查打爆三方 API）。"""

MOD_UPDATE_ERROR_MAX_CHARS = 300
"""单条错误文本上限（可直接展示给用户）。"""

MOD_UPDATE_SOURCE_KINDS = ("thunderstore", "gamebanana", "nexus")
"""可做版本检查的来源；``direct`` / 空来源只提示无法检查。"""

_MOD_UPDATE_VERSION_PREFIX_RE = re.compile(r"^[vV]\s*(?=\d)")
_MOD_UPDATE_VERSION_SPLIT_RE = re.compile(r"[^0-9a-z]+")


class ModUpdateFlowMixin:
    """已安装 Mod 的来源版本检查与一键更新（由 TianyiService 继承）。"""

    # ------------------------------------------------------------------
    # 公共入口
    # ------------------------------------------------------------------

    async def check_mod_updates(self, game_id: str = "") -> Dict[str, Any]:
        """检查指定游戏已安装 Mod 的来源最新版本（不自动更新）。

        返回 ``{game_id, items, summary, cached, checked_at, message}``：
        ``items`` 每条固定包含 ``key / name / source / current_version /
        latest_version / current_file_id / latest_file_id / update_available /
        unknown / error / page_url``；``summary`` 汇总总数 / 可更新 / 未知 /
        失败。任一来源查询失败只写入该条 ``error``，其它条目继续检查。
        """
        _record, target, _game_root = self._require_installed_game_record(game_id)
        listed = await self.list_game_mods(target)
        installed = [
            dict(item)
            for item in (listed.get("items") or [])
            if isinstance(item, Mapping)
        ]
        fingerprint = self._mod_update_cache_fingerprint(target, installed)
        cached = self._mod_update_cache_get(target, fingerprint)
        if cached is not None:
            cached = dict(cached)
            cached["cached"] = True
            summary = cached.get("summary")
            if isinstance(summary, Mapping):
                cached["summary"] = {**summary, "cached": True}
            return cached

        semaphore = asyncio.Semaphore(max(1, int(MOD_UPDATE_CHECK_MAX_CONCURRENCY)))
        checked = await asyncio.gather(
            *(
                self._mod_update_check_single(target, item, semaphore)
                for item in installed
            )
        )
        results: List[Dict[str, Any]] = [
            dict(item) for item in checked if isinstance(item, Mapping)
        ]
        payload = self._mod_update_build_payload(target, results, cached=False)
        self._mod_update_cache_put(target, fingerprint, payload)
        return payload

    async def update_mod(
        self, game_id: str = "", key: str = ""
    ) -> Dict[str, Any]:
        """按原来源把指定已安装 Mod 更新到最新版本，返回安装结果。

        - ``key`` 可以是检查结果里的 ``key``（已安装 Mod 记录 id），也可以是
          ``source_key``（如 ``thunderstore:Author-Package``）；
        - 复用现有安装 RPC：Thunderstore 带依赖解析 + 覆盖安装；GameBanana
          指定最新推荐文件；Nexus 自动选择最新主文件；
        - 安装成功后清理同一来源的旧记录（同名旧版本覆盖），并清空检查缓存；
        - Nexus 非 Premium 等无法直链下载的情况原样返回安装链路结果
          （``needs_premium=True`` + ``page_url``）。
        """
        _record, target, _game_root = self._require_installed_game_record(game_id)
        key_text = str(key or "").strip()
        if not key_text:
            raise ValueError("key is empty")
        listed = await self.list_game_mods(target)
        installed = [
            dict(item)
            for item in (listed.get("items") or [])
            if isinstance(item, Mapping)
        ]
        matched = self._mod_update_match_item(installed, key_text)
        if matched is None:
            raise ValueError("未找到要更新的 Mod（可能已被卸载），请刷新列表后重试")
        old_item, old_source = matched
        kind = str(old_source.get("kind") or "").strip()
        if kind not in MOD_UPDATE_SOURCE_KINDS:
            raise ValueError(
                "该 Mod 没有可识别的来源（Thunderstore / GameBanana / Nexus），无法一键更新"
            )
        old_id = str(old_item.get("id") or "").strip()
        busy = self._mod_update_busy_keys()
        busy_key = f"{target}:{old_id}"
        if busy_key in busy:
            raise ValueError("该 Mod 正在更新，请稍候")
        busy.add(busy_key)
        try:
            result, record_version, record_file_id = await self._mod_update_install(
                target, old_item, old_source, kind
            )
        finally:
            busy.discard(busy_key)
        self.clear_mod_update_cache(target)
        snapshot = dict(old_source)
        snapshot["kind"] = kind
        snapshot["source"] = kind
        snapshot["downloaded_at"] = int(time.time())
        record_version_text = str(record_version or "").strip()
        if record_version_text:
            snapshot["version"] = record_version_text
        else:
            # 来源拿不到版本时清掉旧版本，避免新记录继续显示过期版本号。
            snapshot.pop("version", None)
        if record_file_id:
            snapshot["file_id"] = int(record_file_id)
        else:
            snapshot.pop("file_id", None)
        try:
            self._persist_mod_install_source(target, result, override=snapshot)
        except Exception as exc:  # pragma: no cover - 持久化失败不阻断更新结果
            config.logger.warning(
                "更新 Mod 后写入来源元数据失败 game=%s key=%s: %s", target, old_id, exc
            )
        try:
            replaced = await self._mod_update_cleanup_replaced(target, old_item, result)
        except Exception as exc:  # pragma: no cover - 清理失败不阻断更新结果
            config.logger.warning(
                "更新 Mod 后清理旧版本失败 game=%s key=%s: %s", target, old_id, exc
            )
            replaced = {}
        if isinstance(result, Mapping) and replaced:
            result = dict(result)
            result["replace"] = replaced
        return dict(result) if isinstance(result, Mapping) else {"value": result}

    def clear_mod_update_cache(self, game_id: str = "") -> bool:
        """清空 Mod 更新检查缓存（不传 ``game_id`` 时清空全部）；返回是否清到条目。"""
        state = getattr(self, "_mod_update_cache_state", None)
        if not isinstance(state, dict):
            return False
        target = str(game_id or "").strip()
        if target:
            return state.pop(target, None) is not None
        changed = bool(state)
        state.clear()
        return changed

    # ------------------------------------------------------------------
    # 安装来源持久化（GameBanana / Nexus / Thunderstore 安装链路共用）
    # ------------------------------------------------------------------

    def _persist_mod_install_source(
        self,
        game_id: Any,
        result: Any,
        *,
        override: Optional[Mapping[str, Any]] = None,
    ) -> bool:
        """把安装结果的来源摘要写回 metadata sidecar，供列表 / 更新检查使用。

        安装链路本身只按 URL 写 sidecar；GameBanana / Nexus 的 ``mod_id`` /
        ``file_id`` / ``game_domain`` 只有编排层知道，这里补写一次（best-effort，
        失败只记日志，绝不影响安装结果）。
        """
        if not isinstance(result, Mapping):
            return False
        mod = result.get("mod") if isinstance(result.get("mod"), Mapping) else {}
        mod_id = str((mod or {}).get("id") or "").strip()
        if not mod_id:
            return False
        snapshot = self._mod_update_source_snapshot(result)
        if isinstance(override, Mapping):
            merged = dict(snapshot)
            for key, value in override.items():
                if value not in (None, ""):
                    merged[key] = value
            snapshot = merged
        snapshot = self._sanitize_mod_source(snapshot)
        if not snapshot:
            return False
        try:
            metadata = self._read_game_mod_metadata(game_id, mod_id)
            payload = dict(metadata) if isinstance(metadata, Mapping) else {}
            payload["source"] = snapshot
            self._write_game_mod_metadata(game_id, mod_id, payload)
            return True
        except Exception as exc:  # pragma: no cover - 磁盘异常只记日志
            config.logger.warning(
                "写入 Mod 来源元数据失败 game=%s mod=%s: %s", game_id, mod_id, exc
            )
            return False

    @classmethod
    def _mod_update_source_snapshot(cls, result: Mapping[str, Any]) -> Dict[str, Any]:
        """把安装结果里的来源摘要归一化为一个 dict（合并 source 与来源详情）。"""
        snapshot: Dict[str, Any] = {}
        source = result.get("source")
        if isinstance(source, Mapping):
            snapshot.update(source)
        for key in ("thunderstore", "gamebanana", "nexus"):
            detail = result.get(key)
            if not isinstance(detail, Mapping):
                continue
            for field, value in detail.items():
                current = snapshot.get(field)
                if current in (None, "", 0, []):
                    snapshot[field] = value
        # 编排层补充字段：result.mod_id / result.file.file_id 等。
        for field in ("mod_id", "game_domain", "page_url", "version"):
            current = snapshot.get(field)
            if current in (None, "", 0):
                snapshot[field] = result.get(field)
        file_info = result.get("file")
        if isinstance(file_info, Mapping):
            if not snapshot.get("file_id"):
                snapshot["file_id"] = file_info.get("file_id")
            if not snapshot.get("filename"):
                snapshot["filename"] = file_info.get("filename")
        return snapshot

    # ------------------------------------------------------------------
    # 单条检查
    # ------------------------------------------------------------------

    async def _mod_update_check_single(
        self,
        game_id: str,
        item: Mapping[str, Any],
        semaphore: asyncio.Semaphore,
    ) -> Dict[str, Any]:
        """检查单条已安装 Mod；任何异常都收敛成该条 ``error``（失败隔离）。"""
        source = self._mod_update_installed_source(item)
        entry = self._mod_update_base_item(item, source)
        kind = str(source.get("kind") or "").strip()
        try:
            async with semaphore:
                if kind == "thunderstore":
                    await self._mod_update_check_thunderstore(entry, source)
                elif kind == "gamebanana":
                    await self._mod_update_check_gamebanana(entry, source)
                elif kind == "nexus":
                    await self._mod_update_check_nexus(entry, source)
                else:
                    err = "该 Mod 没有可识别的来源（Thunderstore / GameBanana / Nexus），无法检查更新"
                    if not str(source.get("page_url") or source.get("url") or "").strip():
                        err = "该 Mod 没有来源信息（旧版本本地安装），无法检查更新"
                    raise ValueError(err)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            entry["error"] = self._mod_update_error_text(exc)
            entry["update_available"] = False
        return entry

    def _mod_update_base_item(
        self, item: Mapping[str, Any], source: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """构造检查结果条目的固定字段（来源识别成功与否都返回同一形状）。"""
        mod_id = str(item.get("id") or "").strip()
        current_version = str(
            source.get("version") or item.get("version") or ""
        ).strip()
        return {
            "key": mod_id,
            "mod_id": mod_id,
            "name": str(item.get("name") or mod_id).strip() or mod_id,
            "source": str(source.get("kind") or "").strip(),
            "source_key": str(source.get("source_key") or "").strip(),
            "current_version": current_version,
            "latest_version": "",
            "current_file_id": self._mod_update_positive_int(source.get("file_id")),
            "latest_file_id": 0,
            "update_available": False,
            "unknown": False,
            "error": "",
            "page_url": str(
                source.get("page_url") or source.get("url") or ""
            ).strip(),
        }

    async def _mod_update_check_thunderstore(
        self, entry: Dict[str, Any], source: Mapping[str, Any]
    ) -> None:
        """Thunderstore：对比 latest ``version_number`` 与安装版本。"""
        namespace = str(source.get("namespace") or "").strip()
        name = str(source.get("name") or "").strip()
        if not namespace or not name:
            raise ValueError("Thunderstore 来源信息缺少 namespace/name，无法检查更新")
        module = self._thunderstore_client_module()
        detail = await module.get_mod(namespace, name)
        detail = detail if isinstance(detail, Mapping) else {}
        latest = detail.get("latest") if isinstance(detail.get("latest"), Mapping) else {}
        latest_version = str((latest or {}).get("version") or "").strip()
        page_url = str(detail.get("page_url") or "").strip()
        if page_url:
            entry["page_url"] = page_url
        entry["latest_version"] = latest_version
        current_version = str(entry.get("current_version") or "").strip()
        if not latest_version or not current_version:
            entry["unknown"] = True
            return
        entry["update_available"] = not self._mod_update_versions_equal(
            current_version, latest_version
        )

    async def _mod_update_check_gamebanana(
        self, entry: Dict[str, Any], source: Mapping[str, Any]
    ) -> None:
        """GameBanana：对比「最新推荐文件」（clean / 未归档）的 file_id。"""
        mod_id = self._mod_update_positive_int(source.get("mod_id"))
        if not mod_id:
            raise ValueError(
                "GameBanana 来源缺少 Mod ID（旧版本安装记录），无法检查更新；"
                "请从香蕉网重新安装一次以记录来源"
            )
        module = self._gamebanana_client_module()
        detail = await module.get_mod(mod_id, include_nsfw=True)
        detail = detail if isinstance(detail, Mapping) else {}
        page_url = str(detail.get("page_url") or "").strip()
        if page_url:
            entry["page_url"] = page_url
        latest_version = str(detail.get("version") or "").strip()
        if latest_version:
            entry["latest_version"] = latest_version
        files = detail.get("files")
        chosen = module.choose_file(files if isinstance(files, list) else [])
        chosen = chosen if isinstance(chosen, Mapping) else {}
        latest_file_id = self._mod_update_positive_int(chosen.get("file_id"))
        entry["latest_file_id"] = latest_file_id
        if not latest_file_id:
            raise ValueError("GameBanana 没有可安装的最新文件（可能全部归档）")
        current_file_id = self._mod_update_positive_int(entry.get("current_file_id"))
        if not current_file_id:
            # 老记录没有 file_id：只要来源明确就提示「未知」，不误报可更新。
            entry["unknown"] = True
            return
        entry["update_available"] = current_file_id != latest_file_id

    async def _mod_update_check_nexus(
        self, entry: Dict[str, Any], source: Mapping[str, Any]
    ) -> None:
        """Nexus：对比 mod detail version；版本缺失时用更新时间判断并标记 unknown。"""
        game_domain = str(source.get("game_domain") or "").strip()
        mod_id = self._mod_update_positive_int(source.get("mod_id"))
        if not game_domain or not mod_id:
            raise ValueError(
                "N 网来源缺少 game_domain/mod_id（旧版本安装记录），无法检查更新；"
                "请从 N 网面板重新安装一次以记录来源"
            )
        module = self._nexus_client_module()
        key = self._nexus_api_key()
        detail = await module.get_mod(key, game_domain, mod_id)
        detail = detail if isinstance(detail, Mapping) else {}
        page_url = str(detail.get("page_url") or "").strip()
        if page_url:
            entry["page_url"] = page_url
        latest_version = str(detail.get("version") or "").strip()
        entry["latest_version"] = latest_version
        current_version = str(entry.get("current_version") or "").strip()
        if latest_version and current_version:
            entry["update_available"] = not self._mod_update_versions_equal(
                current_version, latest_version
            )
            return
        # 拿不到版本：退化为「来源更新时间 > 本地安装时间」推测，并标记 unknown。
        entry["unknown"] = True
        latest_time = self._mod_update_timestamp(
            detail.get("latest_file_update") or detail.get("updated_time")
        )
        installed_time = self._mod_update_timestamp(
            source.get("downloaded_at")
        ) or self._mod_update_timestamp(source.get("updated_at"))
        if latest_time and installed_time:
            entry["update_available"] = latest_time > installed_time

    # ------------------------------------------------------------------
    # 更新执行
    # ------------------------------------------------------------------

    async def _mod_update_install(
        self,
        game_id: str,
        old_item: Mapping[str, Any],
        source: Mapping[str, Any],
        kind: str,
    ) -> Tuple[Any, str, int]:
        """按来源调用现有安装链路，返回 ``(安装结果, 新版本, 新 file_id)``。"""
        if kind == "thunderstore":
            namespace = str(source.get("namespace") or "").strip()
            name = str(source.get("name") or "").strip()
            if not namespace or not name:
                raise ValueError("Thunderstore 来源信息缺少 namespace/name，无法更新")
            module = self._thunderstore_client_module()
            detail = await module.get_mod(namespace, name)
            detail = detail if isinstance(detail, Mapping) else {}
            latest = detail.get("latest") if isinstance(detail.get("latest"), Mapping) else {}
            latest_version = str((latest or {}).get("version") or "").strip()
            if not latest_version:
                raise ValueError("Thunderstore 未返回最新版本号，无法更新")
            result = await self.install_thunderstore_mod(
                game_id=game_id,
                namespace=namespace,
                name=name,
                version=latest_version,
                include_dependencies=True,
                dependency_policy="install",
            )
            return result, latest_version, 0
        if kind == "gamebanana":
            mod_id = self._mod_update_positive_int(source.get("mod_id"))
            if not mod_id:
                raise ValueError("GameBanana 来源缺少 Mod ID，无法更新")
            module = self._gamebanana_client_module()
            detail = await module.get_mod(mod_id, include_nsfw=True)
            detail = detail if isinstance(detail, Mapping) else {}
            files = detail.get("files")
            chosen = module.choose_file(files if isinstance(files, list) else [])
            chosen = chosen if isinstance(chosen, Mapping) else {}
            latest_file_id = self._mod_update_positive_int(chosen.get("file_id"))
            if not latest_file_id:
                raise ValueError("GameBanana 没有可安装的最新文件，无法更新")
            result = await self.install_gamebanana_mod(
                game_id=game_id,
                mod_id=str(mod_id),
                file_id=str(latest_file_id),
            )
            return result, str(detail.get("version") or "").strip(), latest_file_id
        if kind == "nexus":
            game_domain = str(source.get("game_domain") or "").strip()
            mod_id = self._mod_update_positive_int(source.get("mod_id"))
            if not game_domain or not mod_id:
                raise ValueError("N 网来源缺少 game_domain/mod_id，无法更新")
            module = self._nexus_client_module()
            key = self._nexus_api_key()
            detail = await module.get_mod(key, game_domain, mod_id)
            detail = detail if isinstance(detail, Mapping) else {}
            latest_version = str(detail.get("version") or "").strip()
            # file_id 传空：由 resolve_download 自动挑选最新主文件（非 Premium 会返回
            # needs_premium=True 而不抛异常，由 UI 引导打开页面）。
            result = await self.install_nexus_mod(
                game_id=game_id,
                game_domain=game_domain,
                mod_id=str(mod_id),
                file_id="",
            )
            return result, latest_version, 0
        raise ValueError("不支持的 Mod 来源，无法更新")

    async def _mod_update_cleanup_replaced(
        self,
        game_id: str,
        old_item: Mapping[str, Any],
        install_result: Any,
    ) -> Dict[str, Any]:
        """更新成功后删除同一来源的旧记录（同名旧版本覆盖安装）。

        新安装会生成新的 Mod 记录；这里把「同一来源标识」的旧记录卸载掉，避免
        列表里同一 Mod 出现新旧两份。只在新安装明确成功（``ok`` 不为 False、
        无 ``needs_premium``）时执行；卸载失败只记 warnings，不影响更新结果。
        """
        if not isinstance(install_result, Mapping):
            return {}
        if install_result.get("ok") is False or install_result.get("needs_premium"):
            return {}
        mod = (
            install_result.get("mod")
            if isinstance(install_result.get("mod"), Mapping)
            else {}
        )
        new_id = str((mod or {}).get("id") or "").strip()
        if not new_id:
            return {}
        old_source = self._mod_update_installed_source(old_item)
        old_identity = self._mod_update_source_identity(old_source)
        old_name = str(old_item.get("name") or "").strip().casefold()
        listed = await self.list_game_mods(game_id)
        removed: List[str] = []
        warnings: List[str] = []
        for candidate in listed.get("items") or []:
            if not isinstance(candidate, Mapping):
                continue
            candidate_id = str(candidate.get("id") or "").strip()
            if not candidate_id or candidate_id == new_id:
                continue
            candidate_source = self._mod_update_installed_source(candidate)
            candidate_identity = self._mod_update_source_identity(candidate_source)
            same_origin = bool(old_identity) and candidate_identity == old_identity
            same_name = bool(old_name) and str(candidate.get("name") or "").strip().casefold() == old_name
            if not same_origin and not (same_name and candidate_id == str(old_item.get("id") or "")):
                continue
            try:
                await self.uninstall_game_mod(game_id, candidate_id)
                removed.append(candidate_id)
            except Exception as exc:
                warnings.append(
                    f"清理旧版本 {candidate.get('name') or candidate_id} 失败：{self._mod_update_error_text(exc)}"
                )
        detail: Dict[str, Any] = {"removed_mod_ids": removed}
        if warnings:
            detail["warnings"] = warnings
        # 旧 Mod 的优先级 / 启用状态尽量保留到新记录（失败不影响更新）。
        old_priority = old_item.get("priority")
        try:
            old_priority_value = int(old_priority)
        except (TypeError, ValueError):
            old_priority_value = None
        if old_priority_value is not None:
            try:
                await self.set_game_mod_priority(
                    game_id, new_id, priority=old_priority_value
                )
                detail["priority"] = old_priority_value
            except Exception:
                pass
        if old_item.get("enabled") is False:
            try:
                await self.set_game_mod_enabled(game_id, new_id, enabled=False)
                detail["disabled"] = True
            except Exception:
                pass
        return detail

    # ------------------------------------------------------------------
    # 已安装记录 -> 来源标识
    # ------------------------------------------------------------------

    @classmethod
    def _mod_update_installed_source(
        cls, item: Mapping[str, Any]
    ) -> Dict[str, Any]:
        """从已安装 Mod 条目解析来源标识（sidecar source，缺失时回退 URL）。"""
        raw = item.get("source") if isinstance(item.get("source"), Mapping) else {}
        source: Dict[str, Any] = {}
        for key in (
            "kind",
            "source",
            "url",
            "page_url",
            "namespace",
            "name",
            "version",
            "community",
            "filename",
            "game_domain",
            "game_name",
        ):
            value = (raw or {}).get(key)
            if isinstance(value, str) and value.strip():
                source[key] = value.strip()
        for key in ("mod_id", "file_id", "downloaded_at", "updated_at"):
            number = cls._mod_update_positive_int((raw or {}).get(key))
            if number:
                source[key] = number
        if not source.get("version"):
            version = str(item.get("version") or "").strip()
            if version:
                source["version"] = version
        kind = str(source.get("kind") or source.get("source") or "").strip().lower()
        if kind not in MOD_UPDATE_SOURCE_KINDS:
            fallback = cls._mod_update_parse_source_url(
                str(source.get("page_url") or source.get("url") or "")
            )
            if kind == "direct":
                source["kind"] = str(fallback.get("kind") or "direct")
            elif fallback.get("kind"):
                source["kind"] = fallback["kind"]
            source.update(
                {key: value for key, value in fallback.items() if key not in source}
            )
        else:
            source["kind"] = kind
        source["source_key"] = cls._mod_update_source_identity(source)
        return source

    @classmethod
    def _mod_update_parse_source_url(cls, raw_url: str) -> Dict[str, Any]:
        """从来源页面 / 下载 URL 尽量还原来源标识（兼容旧版本安装记录）。"""
        text = str(raw_url or "").strip()
        if not text:
            return {}
        try:
            parsed = urlparse(text)
        except ValueError:
            return {}
        host = str(parsed.hostname or "").strip().lower().rstrip(".")
        parts = [unquote(part) for part in parsed.path.split("/") if part]
        result: Dict[str, Any] = {}
        if host == "thunderstore.io" or host.endswith(".thunderstore.io"):
            if len(parts) >= 4 and parts[0] == "package":
                result = {
                    "kind": "thunderstore",
                    "namespace": parts[1],
                    "name": parts[2],
                    "version": parts[3],
                }
            elif "p" in parts:
                index = parts.index("p")
                if len(parts) >= index + 3:
                    result = {
                        "kind": "thunderstore",
                        "namespace": parts[index + 1],
                        "name": parts[index + 2],
                    }
                    if len(parts) >= index + 4:
                        result["version"] = parts[index + 3]
        elif host == "gamebanana.com" or host.endswith(".gamebanana.com"):
            if len(parts) >= 2 and parts[0] == "dl":
                file_id = cls._mod_update_positive_int(parts[1])
                if file_id:
                    result = {"kind": "gamebanana", "file_id": file_id}
            elif len(parts) >= 2 and parts[0] == "mods":
                mod_id = cls._mod_update_positive_int(parts[1])
                if mod_id:
                    result = {"kind": "gamebanana", "mod_id": mod_id}
        elif "nexusmods.com" in host:
            if "mods" in parts:
                index = parts.index("mods")
                mod_id = cls._mod_update_positive_int(
                    parts[index + 1] if len(parts) > index + 1 else ""
                )
                domain = parts[0] if index >= 1 else ""
                if mod_id:
                    result = {"kind": "nexus", "mod_id": mod_id}
                    if domain and domain not in {"www", "mods"}:
                        result["game_domain"] = domain
        for key in ("namespace", "name", "version", "game_domain"):
            if not result.get(key):
                result.pop(key, None)
        return result

    @classmethod
    def _mod_update_source_identity(cls, source: Mapping[str, Any]) -> str:
        """同一来源的稳定标识（用于结果 source_key / 旧记录去重）。"""
        kind = str(source.get("kind") or "").strip().lower()
        if kind == "thunderstore":
            namespace = str(source.get("namespace") or "").strip()
            name = str(source.get("name") or "").strip()
            if namespace and name:
                return f"thunderstore:{namespace.lower()}/{name.lower()}"
        elif kind == "gamebanana":
            mod_id = cls._mod_update_positive_int(source.get("mod_id"))
            if mod_id:
                return f"gamebanana:{mod_id}"
        elif kind == "nexus":
            domain = str(source.get("game_domain") or "").strip().lower()
            mod_id = cls._mod_update_positive_int(source.get("mod_id"))
            if domain and mod_id:
                return f"nexus:{domain}:{mod_id}"
        return ""

    @classmethod
    def _mod_update_match_item(
        cls, items: List[Mapping[str, Any]], key: str
    ) -> Optional[Tuple[Mapping[str, Any], Dict[str, Any]]]:
        """按记录 id / source_key 定位要更新的已安装 Mod。"""
        for item in items:
            if str(item.get("id") or "").strip() == key:
                return item, cls._mod_update_installed_source(item)
        for item in items:
            source = cls._mod_update_installed_source(item)
            if source.get("source_key") and source["source_key"] == key:
                return item, source
        return None

    # ------------------------------------------------------------------
    # 结果汇总 / 缓存
    # ------------------------------------------------------------------

    def _mod_update_build_payload(
        self,
        game_id: str,
        items: List[Dict[str, Any]],
        *,
        cached: bool,
    ) -> Dict[str, Any]:
        """汇总 items + summary，并生成可直接展示的 message。"""
        updatable = sum(1 for item in items if item.get("update_available"))
        unknown = sum(1 for item in items if item.get("unknown") and not item.get("error"))
        failed = sum(1 for item in items if item.get("error"))
        checked_at = int(time.time())
        if updatable:
            message = f"有 {updatable} 个 Mod 可更新"
            if failed:
                message += f"，{failed} 个检查失败"
        elif failed:
            message = f"{failed} 个 Mod 检查失败，可稍后重试"
        elif items:
            message = "已安装 Mod 均为最新版本"
        else:
            message = "还没有已安装的 Mod"
        return {
            "game_id": game_id,
            "items": items,
            "summary": {
                "total": len(items),
                "checked": len(items) - failed,
                "updatable": updatable,
                "unknown": unknown,
                "failed": failed,
                "cached": bool(cached),
                "checked_at": checked_at,
            },
            "cached": bool(cached),
            "checked_at": checked_at,
            "message": message,
        }

    def _mod_update_cache_fingerprint(
        self, game_id: str, items: List[Mapping[str, Any]]
    ) -> str:
        """缓存指纹：已安装 Mod 的记录 / 版本 / 来源变化时自动失效。"""
        parts: List[str] = [f"game={game_id}", "v=1"]
        for item in sorted(items, key=lambda entry: str(entry.get("id") or "")):
            source = self._mod_update_installed_source(item)
            parts.append(
                "|".join(
                    [
                        str(item.get("id") or ""),
                        str(item.get("version") or ""),
                        str(source.get("source_key") or ""),
                        str(source.get("version") or ""),
                        str(source.get("file_id") or ""),
                        str(source.get("downloaded_at") or ""),
                    ]
                )
            )
        digest = hashlib.sha256("\n".join(parts).encode("utf-8", "replace")).hexdigest()
        return digest[:32]

    def _mod_update_cache_get(
        self, game_id: str, fingerprint: str
    ) -> Optional[Dict[str, Any]]:
        """读取未过期的检查缓存（返回 payload 副本）。"""
        state = getattr(self, "_mod_update_cache_state", None)
        if not isinstance(state, dict):
            return None
        entry = state.get(game_id)
        if not isinstance(entry, Mapping):
            return None
        if entry.get("fingerprint") != fingerprint:
            return None
        try:
            expires_at = float(entry.get("expires_at") or 0.0)
        except (TypeError, ValueError):
            return None
        if time.monotonic() >= expires_at:
            return None
        payload = entry.get("payload")
        return dict(payload) if isinstance(payload, Mapping) else None

    def _mod_update_cache_put(
        self, game_id: str, fingerprint: str, payload: Mapping[str, Any]
    ) -> None:
        """写入检查缓存（同一游戏只保留最新结果；最多保留 32 个游戏）。"""
        state = getattr(self, "_mod_update_cache_state", None)
        if not isinstance(state, dict):
            state = {}
            self._mod_update_cache_state = state
        if len(state) >= 32 and game_id not in state:
            state.clear()
        state[game_id] = {
            "fingerprint": fingerprint,
            "expires_at": time.monotonic() + max(0.0, float(MOD_UPDATE_CACHE_TTL_SECONDS)),
            "payload": dict(payload),
        }

    def _mod_update_busy_keys(self) -> set:
        """进程内「正在更新」的 key 集合（避免同一 Mod 被并发更新）。"""
        busy = getattr(self, "_mod_update_busy_state", None)
        if not isinstance(busy, set):
            busy = set()
            self._mod_update_busy_state = busy
        return busy

    # ------------------------------------------------------------------
    # 纯工具函数
    # ------------------------------------------------------------------

    @staticmethod
    def _mod_update_positive_int(value: Any) -> int:
        """非负整数归一化（bool / 非法值返回 0）。"""
        if isinstance(value, bool):
            return 0
        if isinstance(value, int):
            return max(0, value)
        if isinstance(value, float):
            return max(0, int(value))
        text = str(value or "").strip()
        if not text:
            return 0
        try:
            return max(0, int(text))
        except (TypeError, ValueError):
            return 0

    @staticmethod
    def _mod_update_timestamp(value: Any) -> int:
        """时间戳归一化（unix 秒；bool / 非法值返回 0）。"""
        if isinstance(value, bool):
            return 0
        if isinstance(value, (int, float)):
            return max(0, int(value))
        text = str(value or "").strip()
        if not text:
            return 0
        try:
            return max(0, int(float(text)))
        except (TypeError, ValueError):
            return 0

    @classmethod
    def _mod_update_version_tokens(cls, value: Any) -> Tuple[str, ...]:
        """版本号 tokens（用于比较；``v1.0`` / ``1.0.0`` 等价）。"""
        text = str(value or "").strip().casefold()
        if not text:
            return ()
        text = _MOD_UPDATE_VERSION_PREFIX_RE.sub("", text)
        tokens = [token for token in _MOD_UPDATE_VERSION_SPLIT_RE.split(text) if token]
        # 去掉末尾的纯 0 段：1.0 == 1.0.0。
        while tokens and tokens[-1].isdigit() and int(tokens[-1]) == 0:
            tokens.pop()
        return tuple(tokens)

    @classmethod
    def _mod_update_versions_equal(cls, left: Any, right: Any) -> bool:
        """宽松版本比较：忽略 ``v`` 前缀与末尾 0 段，其余按 token 比较。"""
        left_tokens = cls._mod_update_version_tokens(left)
        right_tokens = cls._mod_update_version_tokens(right)
        if left_tokens and right_tokens:
            return left_tokens == right_tokens
        return str(left or "").strip().casefold() == str(right or "").strip().casefold()

    @staticmethod
    def _mod_update_error_text(exc: BaseException) -> str:
        """把来源异常转成可展示文本（空消息用兜底文案，长度受限）。"""
        text = str(exc or "").strip() or "查询失败"
        text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
        return text[:MOD_UPDATE_ERROR_MAX_CHARS]
