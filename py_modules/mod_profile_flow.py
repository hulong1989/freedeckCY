"""Mods 域：Profile 导出/检查/匹配计划/应用。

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
from mods_flow import ModsFlowMixin
from tianyi_store import TianyiInstalledGame

class ModProfileFlowMixin:
    """Mods 域：Profile 导出/检查/匹配计划/应用。"""

    MOD_PROFILE_FILE_MAX_BYTES = 1024 * 1024

    def _default_mod_profile_output_path(self, game_id: str) -> str:
        """默认导出路径：下载目录中的 freedeckCY-mod-profile-<game>-<时间>.json。"""
        settings = getattr(self.store, "settings", None)
        directory = str(getattr(settings, "download_dir", "") or "").strip()
        if not directory:
            directory = str(getattr(self.plugin, "downloads_dir", "") or "").strip()
        if not directory:
            directory = str(getattr(config, "DOWNLOADS_DIR", "") or "").strip()
        if not directory:
            directory = os.path.join(os.path.expanduser("~"), "Downloads")
        directory = os.path.abspath(os.path.expanduser(directory))
        os.makedirs(directory, mode=0o700, exist_ok=True)
        # 文件名只允许安全字符，避免 game_id 里的分隔符/控制字符进入路径。
        safe_game = re.sub(r"[^A-Za-z0-9._-]+", "_", str(game_id or "")).strip("._-")[:64]
        safe_game = safe_game or "game"
        filename = (
            f"freedeckCY-mod-profile-{safe_game}-"
            f"{time.strftime('%Y%m%d-%H%M%S')}.json"
        )
        return os.path.join(directory, filename)

    def _normalize_mod_profile_output_path(self, output_path: Any, game_id: str) -> str:
        """校验导出路径：绝对路径、父目录存在、非符号链接、扩展名 .json。"""
        raw = str(output_path or "").strip()
        if not raw:
            return self._default_mod_profile_output_path(game_id)
        expanded = os.path.expanduser(raw)
        if not os.path.isabs(expanded):
            raise ValueError("导出路径必须是绝对路径")
        path = os.path.abspath(expanded)
        if os.path.islink(path):
            raise ValueError("导出路径不能是符号链接")
        if os.path.isdir(path):
            raise ValueError("导出路径不能是目录")
        parent = os.path.dirname(path)
        if not parent or not os.path.isdir(parent):
            raise ValueError("导出目录不存在，请先创建")
        if os.path.splitext(path)[1].lower() != ".json":
            raise ValueError("导出文件扩展名必须是 .json")
        return path

    def _normalize_mod_profile_input_path(self, path: Any) -> str:
        """校验导入/检查路径：存在、普通文件、非符号链接、.json 且不超过 1MB。"""
        raw = str(path or "").strip()
        if not raw:
            raise ValueError("Mod 配置档案路径不能为空")
        target = os.path.abspath(os.path.expanduser(raw))
        if os.path.islink(target):
            raise ValueError("Mod 配置档案不能是符号链接")
        if not os.path.exists(target):
            raise ValueError("Mod 配置档案不存在")
        if not os.path.isfile(target):
            raise ValueError("Mod 配置档案不是普通文件")
        if os.path.splitext(target)[1].lower() != ".json":
            raise ValueError("Mod 配置档案扩展名必须是 .json")
        try:
            size = os.path.getsize(target)
        except OSError as exc:
            raise ValueError("无法读取 Mod 配置档案") from exc
        if size > self.MOD_PROFILE_FILE_MAX_BYTES:
            raise ValueError("Mod 配置档案超过 1MB 上限")
        return target

    @staticmethod
    def _normalize_mod_profile_plan(plan: Mapping[str, Any]) -> Dict[str, Any]:
        """把 plan_import 返回值收敛为固定键的 JSON-safe dict。"""
        clean: Dict[str, Any] = {}
        for key in (
            "matched",
            "missing",
            "version_mismatch",
            "unknown",
            "actions",
            "warnings",
        ):
            value = plan.get(key)
            clean[key] = list(value) if isinstance(value, (list, tuple)) else []
        return clean

    @staticmethod
    def _mod_profile_export_entry(item: Mapping[str, Any], enabled: bool) -> Dict[str, Any]:
        """把 list_game_mods 条目收敛成 build_export_document 需要的结构。

        ``source`` 只保留清洗后的 JSON-safe 字段（绝不带本机绝对路径），
        metadata 只带白名单字段，避免把 manifest 里的 source 路径写进导出文件。
        """
        mod_id = str(item.get("id") or "").strip()
        metadata: Dict[str, Any] = {}
        for key in ("author", "loader", "kind"):
            value = item.get(key)
            if isinstance(value, str) and value:
                metadata[key] = value
        dependencies = item.get("dependencies")
        if isinstance(dependencies, (list, tuple)):
            metadata["dependencies"] = [
                dict(dep) for dep in dependencies if isinstance(dep, Mapping)
            ]
        return {
            "id": mod_id,
            "name": str(item.get("name") or mod_id),
            "version": str(item.get("version") or ""),
            "priority": ModsFlowMixin._mod_priority(item.get("priority"), 100),
            "enabled": bool(enabled),
            "source": ModsFlowMixin._sanitize_mod_source(item.get("source")),
            "metadata": metadata,
        }

    def _plugin_version_safe(self) -> str:
        """读取插件版本号；失败时返回空串（导出文档的附加信息，不阻断导出）。"""
        try:
            return str(self._plugin_version() or "").strip()
        except Exception:
            return ""

    async def export_game_mod_profile(
        self,
        game_id: str = "",
        profile_name: str = "",
        output_path: str = "",
    ) -> Dict[str, Any]:
        """导出 Mod 配置档案为离线 JSON（默认写到下载目录）。"""
        target, _game_root = self._require_installed_game_root(game_id)
        path = self._normalize_mod_profile_output_path(output_path, target)
        module = self._mod_profile_io_module()
        record = self._find_installed_record(game_id=target)
        game_title = (
            str(getattr(record, "game_title", "") or "").strip() if record else ""
        )

        mods_data = await self.list_game_mods(target)
        items = [
            dict(item)
            for item in (mods_data.get("items") or [])
            if isinstance(item, Mapping)
        ]
        profiles_data = await self.list_game_mod_profiles(target)
        raw_profiles = profiles_data.get("profiles")
        profiles: Mapping[str, Any] = (
            raw_profiles if isinstance(raw_profiles, Mapping) else {}
        )
        active_profile = str(profiles_data.get("active_profile") or "").strip()

        wanted = str(profile_name or "").strip()
        if wanted:
            profile = profiles.get(wanted)
            if not isinstance(profile, Mapping):
                raise ValueError(f"Profile 不存在: {wanted}")
            export_name = wanted
            mod_ids = [str(mod_id) for mod_id in (profile.get("mod_ids") or []) if str(mod_id)]
        elif active_profile and isinstance(profiles.get(active_profile), Mapping):
            export_name = active_profile
            mod_ids = [
                str(mod_id)
                for mod_id in (profiles[active_profile].get("mod_ids") or [])
                if str(mod_id)
            ]
        else:
            # 没有 Profile：按当前 enabled 集合生成默认名，并导出同样的集合。
            mod_ids = [
                str(item.get("id") or "").strip()
                for item in items
                if isinstance(item, Mapping)
                and str(item.get("id") or "").strip()
                and self._mod_bool(item.get("enabled"), True)
            ]
            suffix = f"{len(mod_ids)}个Mod" if mod_ids else "空"
            export_name = str(
                module.sanitize_profile_name(f"当前配置-{suffix}") or "profile"
            )
        members = set(mod_ids)
        mods_input = [
            self._mod_profile_export_entry(item, str(item.get("id") or "").strip() in members)
            for item in items
            if str(item.get("id") or "").strip()
        ]

        try:
            document = await self._call_mod_core(
                module,
                "构建 Mod 配置档案",
                "build_export_document",
                target,
                game_title,
                {"name": export_name, "mod_ids": mod_ids},
                mods_input,
                app_version=self._plugin_version_safe(),
                label="Mod Profile 导入导出",
            )
        except ValueError as exc:
            raise ValueError(str(exc) or "构建 Mod 配置档案失败") from exc
        if not isinstance(document, Mapping):
            raise ValueError("构建 Mod 配置档案失败：返回结果无效")
        try:
            written = await self._call_mod_core(
                module,
                "写入 Mod 配置档案",
                "write_export",
                path,
                document,
                label="Mod Profile 导入导出",
            )
        except ValueError as exc:
            raise ValueError(f"导出 Mod 配置档案失败：{exc}") from exc
        result = dict(written) if isinstance(written, Mapping) else {}
        profile_document = document.get("profile")
        document_mods = (
            profile_document.get("mods") if isinstance(profile_document, Mapping) else []
        )
        mod_count = (
            len(document_mods)
            if isinstance(document_mods, (list, tuple))
            else len(mod_ids)
        )
        final_name = (
            str(profile_document.get("name") or "").strip()
            if isinstance(profile_document, Mapping)
            else ""
        ) or export_name
        return {
            "path": str(result.get("path") or path),
            "size_bytes": max(0, _safe_int(result.get("size_bytes"), 0)),
            "sha256": str(result.get("sha256") or "").strip().lower(),
            "profile_name": final_name,
            "mod_count": mod_count,
            "message": f"已导出 Mod 配置档案「{final_name}」（{mod_count} 个 Mod）",
        }

    async def inspect_game_mod_profile_file(self, path: str = "") -> Dict[str, Any]:
        """读取 Mod 配置档案 JSON 的摘要（只读，不应用任何改动）。"""
        target = self._normalize_mod_profile_input_path(path)
        module = self._mod_profile_io_module()
        try:
            summary = await self._call_mod_core(
                module,
                "读取 Mod 配置档案",
                "inspect_export",
                target,
                label="Mod Profile 导入导出",
            )
        except ValueError as exc:
            raise ValueError(f"Mod 配置档案不可用：{exc}") from exc
        result = dict(summary) if isinstance(summary, Mapping) else {"ok": False}
        result["path"] = target
        if not str(result.get("message") or "").strip():
            result["message"] = (
                "Mod 配置档案读取成功"
                if result.get("ok")
                else "Mod 配置档案结构不完整"
            )
        return result

    async def plan_game_mod_profile_import(
        self, game_id: str = "", path: str = ""
    ) -> Dict[str, Any]:
        """生成 Mod 配置档案导入计划（只读，不写入任何设置）。"""
        target, _game_root = self._require_installed_game_root(game_id)
        file_path = self._normalize_mod_profile_input_path(path)
        module = self._mod_profile_io_module()
        try:
            summary = await self._call_mod_core(
                module,
                "读取 Mod 配置档案",
                "inspect_export",
                file_path,
                label="Mod Profile 导入导出",
            )
        except ValueError as exc:
            raise ValueError(f"Mod 配置档案不可用：{exc}") from exc
        if not (isinstance(summary, Mapping) and summary.get("ok")):
            warnings = (
                [str(item) for item in (summary.get("warnings") or [])[:3]]
                if isinstance(summary, Mapping)
                else []
            )
            detail = "；".join(item for item in warnings if item)
            raise ValueError(
                "Mod 配置档案结构不完整" + (f"：{detail}" if detail else "")
            )
        mods_data = await self.list_game_mods(target)
        items = [
            dict(item)
            for item in (mods_data.get("items") or [])
            if isinstance(item, Mapping)
        ]
        try:
            plan = await self._call_mod_core(
                module,
                "生成 Mod 配置导入计划",
                "plan_import",
                file_path,
                items,
                label="Mod Profile 导入导出",
            )
        except ValueError as exc:
            raise ValueError(f"生成导入计划失败：{exc}") from exc
        if not isinstance(plan, Mapping):
            raise ValueError("生成导入计划失败：返回结果无效")
        return {"path": file_path, "plan": self._normalize_mod_profile_plan(plan)}

    async def apply_game_mod_profile_import(
        self, game_id: str = "", path: str = ""
    ) -> Dict[str, Any]:
        """应用 Mod 配置档案导入计划：仅对 matched 设置启停与优先级。

        缺失 / 版本不匹配的 Mod 不阻断导入（只记录在 missing /
        version_mismatch / unknown / warnings 中）；不创建、不改写 Profile 档案。
        """
        target, _game_root = self._require_installed_game_root(game_id)
        # 提前确认核心模块可用，避免执行到一半才发现缺少模块。
        self._mod_profile_io_module()
        plan_data = await self.plan_game_mod_profile_import(target, path)
        file_path = str(plan_data.get("path") or "")
        plan = plan_data.get("plan") if isinstance(plan_data.get("plan"), Mapping) else {}
        normalized = self._normalize_mod_profile_plan(plan)
        matched = normalized["matched"]
        actions = normalized["actions"]
        missing = normalized["missing"]
        version_mismatch = normalized["version_mismatch"]
        unknown = normalized["unknown"]
        warnings = [str(item) for item in normalized["warnings"] if str(item).strip()]

        mods_data = await self.list_game_mods(target)
        current: Dict[str, Dict[str, Any]] = {}
        for item in mods_data.get("items") or []:
            if not isinstance(item, Mapping):
                continue
            mod_id = str(item.get("id") or "").strip()
            if mod_id:
                current[mod_id] = dict(item)

        applied: List[Dict[str, Any]] = []
        errors: List[str] = []
        for index, action in enumerate(actions):
            if not isinstance(action, Mapping):
                continue
            local_id = str(action.get("local_id") or "").strip()
            if not local_id:
                continue
            entry = matched[index] if index < len(matched) and isinstance(matched[index], Mapping) else {}
            label = str(entry.get("name") or local_id).strip() or local_id
            current_item = current.get(local_id) or {}
            want_enabled = self._mod_bool(action.get("enabled"), True)
            current_enabled = self._mod_bool(current_item.get("enabled"), True)
            if want_enabled != current_enabled:
                try:
                    await self.set_game_mod_enabled(target, local_id, want_enabled)
                    applied.append(
                        {
                            "mod_id": local_id,
                            "name": label,
                            "action": "enabled" if want_enabled else "disabled",
                        }
                    )
                    current_item["enabled"] = want_enabled
                except Exception as exc:
                    errors.append(
                        f"「{label}」{'启用' if want_enabled else '禁用'}失败：{exc}"
                    )
            raw_priority = action.get("priority")
            if raw_priority is None:
                continue
            try:
                want_priority = self._mod_priority(raw_priority, 100)
            except ValueError as exc:
                errors.append(f"「{label}」优先级无效：{exc}")
                continue
            current_priority = self._mod_priority(current_item.get("priority"), 100)
            if want_priority != current_priority:
                try:
                    await self.set_game_mod_priority(target, local_id, want_priority)
                    applied.append(
                        {
                            "mod_id": local_id,
                            "name": label,
                            "action": "priority",
                            "priority": want_priority,
                        }
                    )
                    current_item["priority"] = want_priority
                except Exception as exc:
                    errors.append(f"「{label}」调整优先级失败：{exc}")

        if missing:
            warnings.append(f"{len(missing)} 个 Mod 未安装，已跳过")
        if version_mismatch:
            warnings.append(f"{len(version_mismatch)} 个 Mod 版本不匹配，已跳过")
        if unknown:
            warnings.append(f"{len(unknown)} 个 Mod 无法识别，已跳过")
        warnings = list(dict.fromkeys(item for item in warnings if item))

        enabled_count = sum(1 for item in applied if item.get("action") == "enabled")
        disabled_count = sum(1 for item in applied if item.get("action") == "disabled")
        priority_count = sum(1 for item in applied if item.get("action") == "priority")
        if not actions and not missing and not version_mismatch and not unknown:
            message = "配置档案中没有可导入的 Mod"
        else:
            message = (
                f"已导入 Mod 配置档案：匹配 {len(matched)} 个 Mod，"
                f"执行 {len(applied)} 项变更"
            )
            details: List[str] = []
            if enabled_count:
                details.append(f"启用 {enabled_count}")
            if disabled_count:
                details.append(f"禁用 {disabled_count}")
            if priority_count:
                details.append(f"调整优先级 {priority_count}")
            if details:
                message += "（" + " / ".join(details) + "）"
            skipped: List[str] = []
            if missing:
                skipped.append(f"缺失 {len(missing)}")
            if version_mismatch:
                skipped.append(f"版本不匹配 {len(version_mismatch)}")
            if unknown:
                skipped.append(f"无法识别 {len(unknown)}")
            if skipped:
                message += "；跳过 " + "、".join(skipped)
            if errors:
                message += f"；{len(errors)} 项失败"
        return {
            "path": file_path,
            "matched": matched,
            "missing": missing,
            "version_mismatch": version_mismatch,
            "unknown": unknown,
            "actions": applied,
            "errors": errors,
            "warnings": warnings,
            "message": message,
        }
