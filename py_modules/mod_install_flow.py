"""Mods 域：安装、加载器生命周期、启停/卸载/Profile 编排。

从 tianyi_service.py 拆出的 mixin；不反向 import tianyi_service。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import ipaddress
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse

import aiohttp
import config
from archive_bundle import looks_like_multi_volume_name
from service_common import _launch_external, _safe_int
from tianyi_store import TianyiInstalledGame

MOD_EXECUTABLE_WARNING = "Mod 可能包含可执行代码或覆盖游戏文件，请只安装来源可信的 Mod。"

class ModInstallFlowMixin:
    """Mods 域：安装、加载器生命周期、启停/卸载/Profile 编排。"""

    async def _install_game_mod_from_source_dir(
        self,
        target: str,
        game_root: str,
        source_dir: str,
        *,
        priority_value: int = 100,
        name: str = "",
        version: str = "",
        display_source: str = "",
        source_metadata: Optional[Mapping[str, Any]] = None,
        name_hint: str = "",
        allow_low_confidence: bool = False,
        appid: str = "",
        appid_source: str = "unknown",
        game_state: Optional[Mapping[str, Any]] = None,
        extra_warnings: Optional[Sequence[str]] = None,
    ) -> Dict[str, Any]:
        """在已解压的 Mod 源目录上完成安装（本地压缩包 / URL 下载共用）。

        流程：mod_metadata 读取元数据（name/version 为空时按置信度填充）→
        mod_manager.install_from_directory 安装 → metadata sidecar（0600 原子；
        URL 安装额外写入 ``source`` 摘要）→ mod_metadata 校验依赖（缺失/循环
        只告警，不阻断安装）→ 记录游戏版本基准。调用方负责准备/清理临时源目录。
        """
        metadata = await asyncio.to_thread(
            self._read_mod_source_metadata, source_dir, display_source
        )
        fill_name, fill_version = self._mod_metadata_autofill(
            metadata,
            name,
            version,
            allow_low_confidence=allow_low_confidence,
        )
        # 压缩包 / URL 来源的最低优先级名称兜底：不能用临时解压目录名（如 "source"）。
        if not fill_name and name_hint:
            fill_name = name_hint
        data = await self._mod_manager_call(
            "安装 Mod",
            "install_from_directory",
            self._mods_root(),
            target,
            game_root,
            source_dir,
            name=fill_name,
            version=fill_version,
            priority=priority_value,
            enabled=True,
        )
        result = self._mod_result(data)
        result["game_root"] = game_root
        result["appid"] = appid
        result["appid_source"] = appid_source
        result["source"] = appid_source
        # 明确提示：Mod 可能覆盖游戏文件/携带可执行脚本，只装可信来源。
        result["warning"] = MOD_EXECUTABLE_WARNING

        mod = result.get("mod") if isinstance(result.get("mod"), Mapping) else {}
        mod_id = str(mod.get("id") or "").strip() if isinstance(mod, Mapping) else ""
        warnings: List[str] = []
        # 来源解析告警（如 Thunderstore 页面未带版本）排在依赖告警之前。
        for item in extra_warnings or []:
            text = self._mod_metadata_scalar(item, 300)
            if text and text not in warnings:
                warnings.append(text)

        # 元数据落盘：只写 <mods_root>/<game_id>/metadata/，绝不写游戏目录。
        # URL 安装把来源摘要（source dict）一并写进 sidecar，list_game_mods 合并。
        saved_metadata: Dict[str, Any] = (
            dict(metadata) if isinstance(metadata, Mapping) else {}
        )
        if source_metadata:
            saved_metadata["source"] = dict(source_metadata)
        metadata_path = ""
        if mod_id and (metadata or source_metadata):
            try:
                saved_metadata = await asyncio.to_thread(
                    self._write_game_mod_metadata,
                    target,
                    mod_id,
                    saved_metadata,
                    source_path=display_source,
                )
                metadata_path = os.path.join(
                    self._game_mod_metadata_dir(target), mod_id + ".json"
                )
            except Exception as exc:
                config.logger.warning(
                    "写入 Mod 元数据失败 game=%s mod=%s: %s", target, mod_id, exc
                )
                warnings.append(f"元数据写入失败：{exc}")
        result["metadata"] = saved_metadata
        result["metadata_file"] = metadata_path

        # 依赖校验只提示不阻断安装（缺失/版本不满足/循环都会进 warnings）。
        try:
            dependencies = await self._analyze_game_mod_dependencies(target, game_root)
        except Exception as exc:
            config.logger.warning("分析 Mod 依赖失败 game=%s: %s", target, exc)
            dependencies = {
                "ok": True,
                "missing": [],
                "mismatched": [],
                "cycles": [],
                "order": [],
                "warnings": [f"依赖分析失败：{exc}"],
            }
        result["dependencies"] = dependencies
        for item in list(metadata.get("warnings") or []) + list(
            dependencies.get("warnings") or []
        ):
            text = str(item or "").strip()
            if text and text not in warnings:
                warnings.append(text)
        result["warnings"] = warnings[:64]

        # 安装成功后刷新游戏版本记录（失败不阻断安装，仅提示）。
        if isinstance(game_state, Mapping) and game_state:
            try:
                await asyncio.to_thread(
                    self._record_game_mod_game_state,
                    target,
                    game_root,
                    appid,
                    game_state,
                )
            except Exception as exc:
                config.logger.warning("记录游戏版本失败 game=%s: %s", target, exc)
                result["warnings"].append(f"游戏版本记录失败：{exc}")
        return result

    async def install_game_mod(
        self,
        game_id: str,
        source_path: str,
        name: str = "",
        version: str = "",
        priority: int = 100,
    ) -> Dict[str, Any]:
        """从文件夹或压缩包（zip/tar/7z/rar）安装 Mod（默认 priority=100、立即启用）。

        流程：mod_archive 检查并解压到临时目录 → mod_metadata 读取元数据
        （name/version 为空时用高置信度元数据填充；压缩包来源再用包名 stem 兜底，
        避免临时目录名 "source" 变成 Mod 名）→ mod_manager 安装 →
        元数据 0600 原子写入 ``<mods_root>/<game_id>/metadata/<mod_id>.json`` →
        mod_metadata 校验依赖（缺失/循环只告警，不阻断安装）→ 记录游戏版本基准。

        返回在 mod_manager 结果上增加 ``metadata`` / ``metadata_file`` /
        ``dependencies`` / ``warnings`` / ``appid`` / ``appid_source``（真实
        Steam AppID 来源：catalog / record / game_id / unknown）；临时目录在
        finally 中清理。
        """
        record, target, game_root = self._require_installed_game_record(game_id)
        priority_value = self._mod_priority(priority)
        appid, appid_source = self._mod_game_appid_with_source(record, target)
        # 安装时记录当前游戏版本作为后续更新检测的基准（每次安装都刷新基准）。
        game_state = await asyncio.to_thread(
            self._read_game_mod_game_state,
            game_root,
            appid,
            self._mod_steam_libraries(),
        )
        raw_source = str(source_path or "").strip()
        # 解压前先记录压缩包 stem，作为 metadata 置信度低 / 名称为空时的最低
        # 优先级名称候选（避免临时解压目录名 "source" 变成 Mod 名）。
        archive_name_hint = self._mod_source_name_hint(raw_source)
        source_dir, temp_dir = await asyncio.to_thread(
            self._prepare_mod_source, source_path
        )
        # 只有解压根就是临时目录（压缩包内没有唯一顶层目录）时才用压缩包 stem
        # 兜底；若压缩包自带唯一顶层目录，目录名本身更有含义（保持原行为）。
        if not temp_dir or os.path.realpath(source_dir) != os.path.realpath(
            os.path.join(temp_dir, "source")
        ):
            archive_name_hint = ""
        try:
            return await self._install_game_mod_from_source_dir(
                target,
                game_root,
                source_dir,
                priority_value=priority_value,
                name=name,
                version=version,
                display_source=raw_source,
                name_hint=archive_name_hint,
                allow_low_confidence=not temp_dir,
                appid=appid,
                appid_source=appid_source,
                game_state=game_state,
            )
        finally:
            if temp_dir:
                await asyncio.to_thread(shutil.rmtree, temp_dir, ignore_errors=True)

    async def install_game_mod_from_url(
        self, game_id: str, url: str, *, priority: int = 100
    ) -> Dict[str, Any]:
        """从 URL（https .zip 直链 / Thunderstore 页面或下载链接）下载并安装 Mod。

        安全约束：
        - URL 由 mod_source 解析校验（仅 https、拒绝本机/私有地址、拒绝 userinfo）；
        - 下载阶段对真实下载地址与每一跳重定向再次校验（仅 https、最多 3 跳）；
        - aiohttp 超时 total 300s / sock 60s；流式写盘实时限制 ≤2GB；
        - 下载临时目录 0700、压缩包临时文件 0600，成功/失败都会清理；
        - 解压走 mod_archive 安全检查，绝不执行压缩包内任何内容。

        成功后 metadata sidecar 记录 ``source`` 摘要（kind/url/page_url/namespace/
        name/version/community/sha256/downloaded_at），list_game_mods 会合并返回；
        返回在 install_game_mod 结果上增加 ``source`` / ``download``（size_bytes /
        sha256 / filename）以及来源解析/内容类型告警。
        """
        record, target, game_root = self._require_installed_game_record(game_id)
        priority_value = self._mod_priority(priority)
        raw_url = str(url or "").strip()
        if not raw_url:
            raise ValueError("请提供 Mod 的下载地址（https 链接）")
        parsed = await asyncio.to_thread(self._parse_mod_source_url, raw_url)
        download_url = self._resolve_mod_download_url(parsed)
        filename_hint = str(parsed.get("filename") or "").strip()
        appid, appid_source = self._mod_game_appid_with_source(record, target)
        # 安装时记录当前游戏版本作为后续更新检测的基准（每次安装都刷新基准）。
        game_state = await asyncio.to_thread(
            self._read_game_mod_game_state,
            game_root,
            appid,
            self._mod_steam_libraries(),
        )
        download = await self._download_mod_archive(
            download_url, filename_hint=filename_hint
        )
        download_temp = str(download.pop("temp_dir", "") or "")
        source_info: Dict[str, Any] = {}
        try:
            archive_path = str(download.get("path") or "").strip()
            if not archive_path:
                raise ValueError("Mod 下载结果无效")
            source_dir, extract_temp = await asyncio.to_thread(
                self._extract_mod_archive_source, archive_path, label="Mod"
            )
            try:
                source_info = self._mod_source_sidecar(
                    parsed,
                    sha256=str(download.get("sha256") or ""),
                    downloaded_at=int(time.time()),
                )
                parsed_name = str(parsed.get("name") or "").strip()
                parsed_version = str(parsed.get("version") or "").strip()
                # "latest" 只是来源占位版本，不当作真实版本写进 Mod manifest。
                if parsed_version.lower() == "latest":
                    parsed_version = ""
                extra_warnings: List[str] = [
                    str(item or "") for item in (parsed.get("warnings") or [])
                ]
                if download.get("content_type_warning"):
                    extra_warnings.append(str(download["content_type_warning"]))
                result = await self._install_game_mod_from_source_dir(
                    target,
                    game_root,
                    source_dir,
                    priority_value=priority_value,
                    name=parsed_name,
                    version=parsed_version,
                    display_source="",
                    source_metadata=source_info,
                    name_hint=self._mod_source_name_hint(filename_hint),
                    allow_low_confidence=False,
                    appid=appid,
                    appid_source=appid_source,
                    game_state=game_state,
                    extra_warnings=extra_warnings,
                )
            finally:
                await asyncio.to_thread(shutil.rmtree, extract_temp, ignore_errors=True)
        finally:
            if download_temp:
                await asyncio.to_thread(
                    shutil.rmtree, download_temp, ignore_errors=True
                )
        result["source"] = dict(source_info)
        result["download"] = {
            "size_bytes": int(download.get("size_bytes") or 0),
            "sha256": str(download.get("sha256") or ""),
            "filename": str(
                download.get("filename") or filename_hint or "mod.zip"
            ),
        }
        result["warning"] = MOD_EXECUTABLE_WARNING
        host = str(parsed.get("host") or "").strip()
        mod = result.get("mod") if isinstance(result.get("mod"), Mapping) else {}
        mod_name = str(mod.get("name") or "").strip() if isinstance(mod, Mapping) else ""
        label = f"已从 {host} 下载并安装 Mod" if host else "已从 URL 下载并安装 Mod"
        if mod_name:
            label += f"「{mod_name}」"
        result["message"] = label
        return result

    async def get_game_mod_loader(self, game_id: str) -> Dict[str, Any]:
        """检测游戏适用的 Mod 加载器（候选 / 已安装 / 推荐 / 原生 Mod 目录）。"""
        record, target, game_root = self._require_installed_game_record(game_id)
        title = str(getattr(record, "game_title", "") or "")
        appid, appid_source = self._mod_game_appid_with_source(record, target)
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "检测 Mod 加载器",
            "detect_loader",
            game_root,
            game_title=title,
            appid=appid,
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        result["game_id"] = target
        result["game_root"] = game_root
        result["game_title"] = title
        result["appid"] = appid
        result["appid_source"] = appid_source
        result["source"] = appid_source
        recommended = str(result.get("recommended") or "").strip()
        if recommended:
            display = recommended
            for candidate in result.get("candidates") or []:
                if isinstance(candidate, Mapping) and candidate.get("kind") == recommended:
                    display = str(candidate.get("name") or recommended)
                    break
            result["message"] = f"推荐使用 {display}"
        else:
            result["message"] = "未检测到可用的 Mod 加载器"
        return result

    async def install_game_mod_loader(
        self,
        game_id: str,
        loader_kind: str = "",
        source_path: str = "",
    ) -> Dict[str, Any]:
        """安装 Mod 加载器（来源支持已解压目录或 zip/tar/7z/rar 压缩包）。

        loader_kind 兼容常见别名（如 bepinex → beplinex）；核心模块负责安装前
        预检、被覆盖文件备份与失败回滚。
        """
        _record, target, game_root = self._require_installed_game_record(game_id)
        kind_text = str(loader_kind or "").strip()
        if not kind_text:
            raise ValueError("loader_kind 不能为空，例如 bepinex / melonloader / smapi")
        raw = str(source_path or "").strip()
        if not raw:
            raise ValueError("请选择加载器文件夹或压缩包")
        source_dir, temp_dir = await asyncio.to_thread(
            self._prepare_loader_source, raw
        )
        try:
            module = self._mod_loader_module()

            async def _install_from(base_dir: str) -> Any:
                return await self._call_mod_core(
                    module,
                    "安装 Mod 加载器",
                    "install_loader",
                    game_root,
                    kind_text,
                    base_dir,
                    label="Mod 加载器",
                )

            try:
                data = await _install_from(source_dir)
            except ValueError as first_error:
                # 压缩包只有一个顶层目录时，extract_archive 的 source_root 会指向
                # 该目录（如 BepInEx/）；core 需要的是包含它的解压根目录，重试一次。
                extract_root = os.path.join(temp_dir, "source") if temp_dir else ""
                retryable = bool(
                    extract_root
                    and os.path.isdir(extract_root)
                    and os.path.realpath(source_dir) != os.path.realpath(extract_root)
                )
                if not retryable:
                    raise
                try:
                    data = await _install_from(extract_root)
                except ValueError:
                    raise first_error
        finally:
            if temp_dir:
                await asyncio.to_thread(shutil.rmtree, temp_dir, ignore_errors=True)
        result = self._mod_result(data)
        result["game_id"] = target
        result["game_root"] = game_root
        return result

    async def _resolve_game_loader_kind(
        self,
        record: Any,
        game_id: str,
        game_root: str,
        loader_kind: Any,
    ) -> str:
        """解析游戏要操作的加载器：显式 loader_kind 优先，否则用检测推荐 / 已安装。"""
        kind_text = str(loader_kind or "").strip()
        if kind_text:
            return kind_text
        module = self._mod_loader_module()
        title = str(getattr(record, "game_title", "") or "")
        appid, _appid_source = self._mod_game_appid_with_source(record, game_id)
        data = await self._call_mod_core(
            module,
            "检测 Mod 加载器",
            "detect_loader",
            game_root,
            game_title=title,
            appid=appid,
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        recommended = str(result.get("recommended") or "").strip()
        if recommended:
            return recommended
        for item in result.get("installed") or []:
            installed = str(item or "").strip()
            if installed:
                return installed
        raise ValueError("未能确定 Mod 加载器，请先安装加载器或指定 loader_kind")

    def _game_native_mod_display_path(
        self, game_root: str, loader_kind: Any, mod_path: Any
    ) -> str:
        """把用户传入的原生 Mod 路径归一化为可读绝对路径（仅用于展示）。"""
        text = str(mod_path or "").strip()
        if not text:
            return ""
        expanded = os.path.expanduser(text)
        if os.path.isabs(expanded):
            return os.path.abspath(expanded)
        normalized = expanded.replace("\\", "/").strip("/")
        if not normalized or normalized in {".", ".."} or ".." in normalized.split("/"):
            return text
        direct = os.path.join(game_root, *normalized.split("/"))
        if os.path.lexists(direct) or os.path.lexists(direct + ".disabled"):
            return direct
        module = self._mod_loader_module()
        try:
            mod_dir = module.loader_mod_dir(game_root, loader_kind)
            mod_dir_rel = os.path.relpath(mod_dir, game_root).replace(os.sep, "/")
        except (OSError, ValueError):
            return direct
        parts = normalized.split("/")
        prefix_parts = [
            part for part in mod_dir_rel.split("/") if part and part != "."
        ]
        # 用户可能已经带了原生 Mod 目录前缀（如 Mods/MyMod），也可能只给 Mod 名。
        if prefix_parts and parts[: len(prefix_parts)] == prefix_parts:
            parts = parts[len(prefix_parts) :]
        if not parts:
            return mod_dir
        candidate = os.path.join(mod_dir, *parts)
        if os.path.lexists(candidate) or os.path.lexists(candidate + ".disabled"):
            return candidate
        return candidate

    async def list_game_mod_loader_backups(self, game_id: str) -> Dict[str, Any]:
        """列出游戏目录下的加载器安装备份（``.freedeckcy-loader-backup``）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "读取加载器备份",
            "list_loader_backups",
            game_root,
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        items = result.get("items")
        result["items"] = (
            [dict(item) for item in items if isinstance(item, Mapping)]
            if isinstance(items, list)
            else []
        )
        try:
            total = int(result.get("total") or 0)
        except (TypeError, ValueError):
            total = len(result["items"])
        result["total"] = max(0, total)
        result["game_id"] = target
        result["game_root"] = game_root
        if not result["message"]:
            result["message"] = (
                f"共有 {result['total']} 个加载器备份"
                if result["total"]
                else "暂无加载器备份"
            )
        return result

    async def restore_game_mod_loader_backup(
        self, game_id: str, backup_id: str = "", loader_kind: str = ""
    ) -> Dict[str, Any]:
        """恢复一个加载器安装备份（把被覆盖的游戏文件还原）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        backup_text = str(backup_id or "").strip()
        if not backup_text:
            raise ValueError("backup_id 不能为空")
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "恢复加载器备份",
            "restore_loader_backup",
            game_root,
            backup_text,
            loader_kind=str(loader_kind or "").strip(),
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        result["backup_id"] = str(result.get("backup_id") or backup_text)
        files = result.get("restored_files")
        result["restored_files"] = (
            [str(item) for item in files] if isinstance(files, list) else []
        )
        result["game_id"] = target
        result["game_root"] = game_root
        if not result["message"]:
            result["message"] = f"已恢复 {len(result['restored_files'])} 个文件"
        return result

    async def scan_game_native_mods(
        self, game_id: str, loader_kind: str = ""
    ) -> Dict[str, Any]:
        """扫描加载器原生 Mod 目录（loader_kind 为空时用检测推荐 / 已安装）。"""
        record, target, game_root = self._require_installed_game_record(game_id)
        kind = await self._resolve_game_loader_kind(
            record, target, game_root, loader_kind
        )
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "扫描原生 Mod",
            "scan_native_mods",
            game_root,
            kind,
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        result["loader_kind"] = str(result.get("loader_kind") or kind)
        items = result.get("items")
        result["items"] = (
            [dict(item) for item in items if isinstance(item, Mapping)]
            if isinstance(items, list)
            else []
        )
        result["supported"] = bool(result.get("supported"))
        result["game_id"] = target
        result["game_root"] = game_root
        if not result["message"]:
            result["message"] = (
                f"发现 {len(result['items'])} 个原生 Mod"
                if result["items"]
                else "未发现原生 Mod"
            )
        return result

    async def set_game_native_mod_enabled(
        self,
        game_id: str,
        loader_kind: str = "",
        mod_path: str = "",
        enabled: bool = True,
    ) -> Dict[str, Any]:
        """启用/禁用加载器原生 Mod（不经过 mod_manager 部署）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        kind_text = str(loader_kind or "").strip()
        if not kind_text:
            raise ValueError("loader_kind 不能为空，例如 beplinex / smapi")
        path_text = str(mod_path or "").strip()
        if not path_text:
            raise ValueError("mod_path 不能为空")
        want_enabled = self._mod_bool(enabled, True)
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "切换原生 Mod 启用状态",
            "set_native_mod_enabled",
            game_root,
            kind_text,
            path_text,
            want_enabled,
            label="Mod 加载器",
        )
        changed = bool(data)
        display_path = self._game_native_mod_display_path(
            game_root, kind_text, path_text
        )
        if changed:
            message = f"已{'启用' if want_enabled else '禁用'} {display_path or path_text}"
        else:
            message = "该加载器不支持原生 Mod 启停"
        return {
            "changed": changed,
            "path": display_path,
            "enabled": want_enabled,
            "loader_kind": kind_text,
            "game_id": target,
            "game_root": game_root,
            "message": message,
        }

    async def uninstall_game_mod_loader(
        self,
        game_id: str,
        loader_kind: str = "",
        remove_mods: bool = False,
    ) -> Dict[str, Any]:
        """卸载 Mod 加载器自身文件（默认保留原生 Mod 目录）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        kind_text = str(loader_kind or "").strip()
        if not kind_text:
            raise ValueError("loader_kind 不能为空，例如 beplinex / smapi")
        want_mods = self._mod_bool(remove_mods, False)
        module = self._mod_loader_module()
        data = await self._call_mod_core(
            module,
            "卸载 Mod 加载器",
            "uninstall_loader",
            game_root,
            kind_text,
            remove_mods=want_mods,
            label="Mod 加载器",
        )
        result = self._mod_result(data)
        removed = result.get("removed")
        result["removed"] = (
            [str(item) for item in removed] if isinstance(removed, list) else []
        )
        kept_mods = result.get("kept_mods")
        result["kept_mods"] = (
            [str(item) for item in kept_mods] if isinstance(kept_mods, list) else []
        )
        result["loader_kind"] = str(result.get("loader_kind") or kind_text)
        result["remove_mods"] = want_mods
        result["game_id"] = target
        result["game_root"] = game_root
        if not result["message"]:
            result["message"] = (
                f"已卸载加载器（删除 {len(result['removed'])} 项）"
                if result["removed"]
                else "未检测到该加载器，无需卸载"
            )
        return result

    async def open_game_loader_folder(
        self, game_id: str, loader_kind: str = ""
    ) -> Dict[str, Any]:
        """用系统文件管理器打开加载器原生 Mod 目录（不存在时先创建）。"""
        record, target, game_root = self._require_installed_game_record(game_id)
        kind = await self._resolve_game_loader_kind(
            record, target, game_root, loader_kind
        )
        module = self._mod_loader_module()
        try:
            folder = await asyncio.to_thread(module.loader_mod_dir, game_root, kind)
        except ValueError as exc:
            raise ValueError(str(exc) or "加载器 Mod 目录不可用") from exc
        root_real = os.path.realpath(game_root)
        folder_real = os.path.realpath(folder)
        try:
            inside = os.path.commonpath([root_real, folder_real]) == root_real
        except ValueError:
            inside = False
        if not inside:
            raise ValueError("加载器 Mod 目录越界，已拒绝打开")
        if os.path.islink(folder):
            raise ValueError("加载器 Mod 目录不能是符号链接")
        if os.path.lexists(folder) and not os.path.isdir(folder):
            raise ValueError("加载器 Mod 目录被文件占用，无法打开")
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
        except OSError as exc:
            raise ValueError(f"创建加载器 Mod 目录失败：{exc}") from exc
        await asyncio.to_thread(_launch_external, folder)
        return {
            "game_id": target,
            "loader_kind": kind,
            "path": folder,
            "opened": True,
            "message": f"已打开 {kind} 的 Mod 目录",
        }

    async def get_game_mod_dependencies(self, game_id: str) -> Dict[str, Any]:
        """读取已安装 Mod 元数据并校验依赖（缺失 / 版本不满足 / 循环依赖）。"""
        _record, target, game_root = self._require_installed_game_record(game_id)
        result = await self._analyze_game_mod_dependencies(target, game_root)
        result["game_id"] = target
        result["game_root"] = game_root
        if result["ok"]:
            result["message"] = "依赖校验通过"
        elif result["missing"]:
            result["message"] = f"缺少 {len(result['missing'])} 个依赖"
        elif result["cycles"]:
            result["message"] = f"检测到 {len(result['cycles'])} 个循环依赖"
        else:
            result["message"] = "存在依赖版本不满足"
        return result

    async def check_game_mod_game_updates(self, game_id: str) -> Dict[str, Any]:
        """对比当前游戏版本与安装 Mod 时记录的基准，判断游戏是否更新。"""
        record, target, game_root = self._require_installed_game_record(game_id)
        appid, appid_source = self._mod_game_appid_with_source(record, target)
        module = self._mod_game_state_module()

        def _read_current() -> Dict[str, Any]:
            """在库里查找 appmanifest 读取当前版本（不依赖游戏安装路径推断库）。"""
            try:
                libraries = module.find_steam_libraries()
            except Exception:
                libraries = []
            state = module.read_game_state(game_root, appid, libraries=libraries)
            return dict(state) if isinstance(state, Mapping) else {}

        try:
            current = await asyncio.to_thread(_read_current)
            comparison = await asyncio.to_thread(
                module.check_updated,
                self._game_mod_state_root(),
                target,
                current,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise ValueError(f"检测游戏更新失败：{exc}") from exc
        data = dict(comparison) if isinstance(comparison, Mapping) else {}
        updated = bool(data.get("updated"))
        changed = [str(field) for field in (data.get("changed_fields") or [])]
        result: Dict[str, Any] = {
            "updated": updated,
            "previous": data.get("previous"),
            "current": data.get("current"),
            "changed_fields": changed,
            "game_id": target,
            "game_root": game_root,
            "appid": appid,
            "appid_source": appid_source,
            # 兼容 UI 对 appid 来源字段的两种命名（appid/source）。
            "source": appid_source,
        }
        previous = data.get("previous")
        current_snapshot = data.get("current")
        previous_key = (
            str(previous.get("version_key") or "")
            if isinstance(previous, Mapping)
            else ""
        )
        current_key = (
            str(current_snapshot.get("version_key") or "")
            if isinstance(current_snapshot, Mapping)
            else ""
        )
        if previous is None:
            result["message"] = "尚未记录游戏版本，首次检测不会判定为更新"
        elif not previous_key or not current_key:
            if not appid:
                result["message"] = (
                    "无法确认该游戏的真实 Steam AppID（缺少 appmanifest），"
                    "当前游戏版本信息未知，不会判定为更新"
                )
            else:
                result["message"] = (
                    "当前游戏版本信息未知（缺少 Steam appmanifest），无法判断是否更新"
                )
        elif updated:
            result["message"] = (
                "检测到游戏已更新（"
                + "、".join(changed or ["version_key"])
                + " 变化），请确认 Mod 是否需要更新"
            )
        else:
            result["message"] = "游戏版本未变化"
        return result

    async def open_game_mod_folder(self, game_id: str) -> Dict[str, Any]:
        """用系统文件管理器打开该游戏的 Mod 管理目录（不存在时先创建）。"""
        target = self._mod_path_component(game_id, "game_id")
        game_dir = await asyncio.to_thread(self._mod_game_dir, target, create=True)
        folder = os.path.join(game_dir, "mods")
        if os.path.islink(folder):
            raise ValueError("Mod 目录不能是符号链接")
        if os.path.lexists(folder) and not os.path.isdir(folder):
            raise ValueError("Mod 目录被文件占用，无法打开")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        await asyncio.to_thread(_launch_external, folder)
        return {
            "game_id": target,
            "path": folder,
            "opened": True,
            "message": "已打开 Mod 目录",
        }

    async def set_game_mod_enabled(
        self, game_id: str, mod_id: str, enabled: bool = True
    ) -> Dict[str, Any]:
        """启用/禁用某个 Mod，并按需重新部署游戏文件。"""
        target, game_root = self._require_installed_game_root(game_id)
        normalized_id = str(mod_id or "").strip()
        if not normalized_id:
            raise ValueError("mod_id is empty")
        data = await self._mod_manager_call(
            "切换 Mod 启用状态",
            "set_enabled",
            self._mods_root(),
            target,
            game_root,
            normalized_id,
            self._mod_bool(enabled, True),
        )
        return self._mod_result(data)

    async def set_game_mod_priority(
        self, game_id: str, mod_id: str, priority: int = 100
    ) -> Dict[str, Any]:
        """调整 Mod 优先级（数值越大越优先，冲突时覆盖低优先级）。"""
        target, game_root = self._require_installed_game_root(game_id)
        normalized_id = str(mod_id or "").strip()
        if not normalized_id:
            raise ValueError("mod_id is empty")
        data = await self._mod_manager_call(
            "设置 Mod 优先级",
            "set_priority",
            self._mods_root(),
            target,
            game_root,
            normalized_id,
            self._mod_priority(priority),
        )
        return self._mod_result(data)

    async def uninstall_game_mod(self, game_id: str, mod_id: str) -> Dict[str, Any]:
        """卸载单个 Mod，并还原它覆盖过的游戏原文件。"""
        target, game_root = self._require_installed_game_root(game_id)
        normalized_id = str(mod_id or "").strip()
        if not normalized_id:
            raise ValueError("mod_id is empty")
        data = await self._mod_manager_call(
            "卸载 Mod", "uninstall_mod", self._mods_root(), target, game_root, normalized_id
        )
        result = self._mod_result(data)
        # 卸载成功后清理对应的 metadata sidecar，避免残留元数据把已卸载 Mod
        # 继续算进依赖图；删除失败不影响卸载结果。
        removed = await asyncio.to_thread(
            self._remove_game_mod_metadata, target, normalized_id
        )
        result["metadata_removed"] = bool(removed)
        return result

    async def restore_vanilla_game_mods(self, game_id: str) -> Dict[str, Any]:
        """停用全部 Mod 并把游戏文件恢复为原版。"""
        target, game_root = self._require_installed_game_root(game_id)
        data = await self._mod_manager_call(
            "恢复游戏原版", "restore_vanilla", self._mods_root(), target, game_root
        )
        return self._mod_result(data)

    async def list_game_mod_profiles(self, game_id: str) -> Dict[str, Any]:
        """列出该游戏保存的 Mod 配置档案。"""
        target, _game_root = self._require_installed_game_root(game_id)
        data = await self._mod_manager_call(
            "读取 Mod 配置档案", "list_profiles", self._mods_root(), target
        )
        return self._mod_result(data)

    async def create_game_mod_profile(self, game_id: str, name: str = "") -> Dict[str, Any]:
        """把当前 Mod 启用状态保存为命名配置档案。"""
        target, _game_root = self._require_installed_game_root(game_id)
        profile_name = str(name or "").strip()
        if not profile_name:
            raise ValueError("配置名称不能为空")
        data = await self._mod_manager_call(
            "创建 Mod 配置档案", "create_profile", self._mods_root(), target, profile_name
        )
        return self._mod_result(data)

    async def apply_game_mod_profile(self, game_id: str, name: str = "") -> Dict[str, Any]:
        """应用一个 Mod 配置档案（重新部署游戏文件）。"""
        target, game_root = self._require_installed_game_root(game_id)
        profile_name = str(name or "").strip()
        if not profile_name:
            raise ValueError("配置名称不能为空")
        data = await self._mod_manager_call(
            "应用 Mod 配置档案",
            "apply_profile",
            self._mods_root(),
            target,
            game_root,
            profile_name,
        )
        return self._mod_result(data)

    async def delete_game_mod_profile(self, game_id: str, name: str = "") -> Dict[str, Any]:
        """删除一个 Mod 配置档案（不影响已部署文件）。"""
        target, _game_root = self._require_installed_game_root(game_id)
        profile_name = str(name or "").strip()
        if not profile_name:
            raise ValueError("配置名称不能为空")
        data = await self._mod_manager_call(
            "删除 Mod 配置档案", "delete_profile", self._mods_root(), target, profile_name
        )
        return self._mod_result(data)
