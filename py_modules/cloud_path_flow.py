"""云存档路径/候选/备份/恢复计划域。

从 tianyi_service.TianyiService 拆出的云存档路径域（P0 渐进拆分，阶段 2B-3）。
不反向导入 tianyi_service；跨文件协作一律 self.xxx()。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import shutil
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from emulator_saves import collect_emulator_save_paths, restore_roots
from save_manifest import load_manifest, match_manifest, resolve_manifest_paths
from service_common import (
    CLOUD_SAVE_RESTORE_CONFLICT_LIMIT,
    _is_within_dir,
    _now_wall_ts,
    _safe_int,
)
from steam_shortcuts import resolve_tianyi_shortcut_sync
from tianyi_client import TianyiApiError, download_cloud_archive, list_cloud_archives
from tianyi_store import TianyiInstalledGame

# 云存档版本时间格式。
CLOUD_SAVE_DATE_FORMAT = "%Y%m%d_%H%M%S"
# Proton 前缀下的常见存档目录（相对 steamuser）。
CLOUD_SAVE_PROTON_BASE_DIRS = (
    ("Documents", "My Games"),
    ("Saved Games",),
    ("AppData", "Roaming"),
    ("AppData", "Local"),
    ("AppData", "LocalLow"),
)
# 安装目录兜底扫描的常见子目录。
CLOUD_SAVE_INSTALL_FALLBACK_DIRS = (
    "save",
    "saves",
    "saved",
    "userdata",
    "profiles",
)
# 扫描深度/命中上限。
CLOUD_SAVE_SCAN_MAX_DEPTH = 6
CLOUD_SAVE_SCAN_MAX_MATCHES = 32
# 单游戏最多收集的源路径数。
CLOUD_SAVE_MAX_SOURCE_PATHS = 24
# 恢复冲突采样数量。
CLOUD_SAVE_RESTORE_CONFLICT_SAMPLES = 16


class CloudPathFlowMixin:
    """云存档路径 / 候选 / 备份 / 恢复计划；由 TianyiService 继承。"""

    def _normalize_existing_dir(self, path: str) -> str:
        """规范化并校验目录存在。"""
        normalized = self._normalize_dir_path(path)
        if not normalized or not os.path.isdir(normalized):
            return ""
        return normalized

    def _normalize_dir_path(self, path: str) -> str:
        """规范化目录路径（允许目录暂不存在）。"""
        raw = str(path or "").strip()
        if not raw:
            return ""
        try:
            normalized = os.path.realpath(os.path.expanduser(raw))
        except Exception:
            return ""
        return str(normalized or "").strip()

    def _dedupe_paths(self, paths: Sequence[str], *, require_existing: bool = False) -> List[str]:
        """目录去重并去除被父目录覆盖的子目录。"""
        normalized: List[str] = []
        seen = set()
        for raw in list(paths or []):
            path = self._normalize_dir_path(str(raw or ""))
            if not path:
                continue
            if require_existing and not os.path.isdir(path):
                continue
            if path in seen:
                continue
            seen.add(path)
            normalized.append(path)

        normalized.sort(key=lambda item: (len(item), item))
        compacted: List[str] = []
        for path in normalized:
            covered = False
            for parent in compacted:
                if path == parent or path.startswith(parent + os.sep):
                    covered = True
                    break
            if not covered:
                compacted.append(path)
            if len(compacted) >= CLOUD_SAVE_MAX_SOURCE_PATHS:
                break
        return compacted

    def _extract_proton_relative_path(self, *, source_path: str, archive_rel_path: str = "") -> str:
        """从 source_path / archive_rel_path 提取 Proton 用户目录下的相对路径。"""

        patterns: Tuple[Tuple[str, ...], ...] = (
            ("Documents", "My Games"),
            ("Saved Games",),
            ("AppData", "Roaming"),
            ("AppData", "LocalLow"),
            ("AppData", "Local"),
        )

        def _match(parts: Sequence[str]) -> str:
            seq = [str(item or "").strip() for item in list(parts or []) if str(item or "").strip()]
            if not seq:
                return ""
            lowered = [item.lower() for item in seq]
            for pattern in patterns:
                token = [str(item or "").strip().lower() for item in pattern if str(item or "").strip()]
                if not token:
                    continue
                max_start = len(lowered) - len(token)
                for idx in range(max(0, max_start + 1)):
                    if lowered[idx: idx + len(token)] == token:
                        return "/".join(seq[idx:])
            return ""

        source_parts = [part for part in Path(self._normalize_dir_path(source_path)).parts if str(part or "").strip()]
        matched = _match(source_parts)
        if matched:
            return matched

        rel_parts = [
            part
            for part in str(archive_rel_path or "").replace("\\", "/").split("/")
            if part and part not in {".", ".."}
        ]
        return _match(rel_parts)

    def _resolve_current_compat_user_dir(self, game_id: str) -> str:
        """解析当前游戏对应的 Proton 用户目录。"""
        target_game_id = str(game_id or "").strip()
        if not target_game_id:
            return ""
        try:
            result = resolve_tianyi_shortcut_sync(game_id=target_game_id)
        except Exception:
            return ""
        return self._normalize_existing_dir(str(result.get("compat_user_dir", "") or ""))

    def _build_cloud_save_game_key(self, game_id: str, game_title: str) -> str:
        """生成稳定 game-key。"""
        token = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(game_id or "").strip()).strip("_")
        if token:
            return token.lower()

        title_token = re.sub(r"[^a-zA-Z0-9._-]+", "_", str(game_title or "").strip()).strip("_")
        if title_token:
            return title_token.lower()

        return f"game_{_now_wall_ts()}"

    def _parse_cloud_save_version_timestamp(self, version_name: str) -> int:
        """从云端版本名中提取时间戳（秒）。"""
        raw_name = str(version_name or "").strip()
        if not raw_name:
            return 0
        stem = raw_name
        if stem.lower().endswith(".7z"):
            stem = stem[:-3]
        stem = stem.strip()
        if not re.fullmatch(r"\d{8}_\d{6}", stem):
            return 0
        try:
            return int(time.mktime(time.strptime(stem, CLOUD_SAVE_DATE_FORMAT)))
        except Exception:
            return 0

    def _format_cloud_save_version_time(self, ts: int, fallback: str) -> str:
        """格式化版本时间显示。"""
        value = _safe_int(ts, 0)
        if value <= 0:
            return str(fallback or "")
        try:
            return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(value))
        except Exception:
            return str(fallback or "")

    def _collect_cloud_restore_games(self) -> List[Dict[str, Any]]:
        """按 game_key 聚合当前已安装游戏。"""
        records = list(self.store.installed_games or [])
        records.sort(key=lambda item: int(item.updated_at or 0), reverse=True)

        grouped: Dict[str, Dict[str, Any]] = {}
        for record in records:
            game_id = str(record.game_id or "").strip()
            game_title = str(record.game_title or "").strip() or "未命名游戏"
            game_key = self._build_cloud_save_game_key(game_id, game_title)
            install_path = self._normalize_existing_dir(str(record.install_path or "").strip())
            if not install_path:
                continue

            item = grouped.get(game_key)
            if item is None:
                item = {
                    "game_id": game_id,
                    "game_title": game_title,
                    "game_key": game_key,
                    "install_paths": [],
                    "updated_at": _safe_int(record.updated_at, 0),
                }
                grouped[game_key] = item

            paths = item.get("install_paths")
            if not isinstance(paths, list):
                paths = []
                item["install_paths"] = paths
            if install_path not in paths:
                paths.append(install_path)

            if game_id and not str(item.get("game_id", "") or "").strip():
                item["game_id"] = game_id
            if _safe_int(record.updated_at, 0) > _safe_int(item.get("updated_at"), 0):
                item["updated_at"] = _safe_int(record.updated_at, 0)
                if game_title:
                    item["game_title"] = game_title
                if game_id:
                    item["game_id"] = game_id

        games = list(grouped.values())
        games.sort(
            key=lambda row: (
                -_safe_int(row.get("updated_at"), 0),
                str(row.get("game_title", "") or "").lower(),
                str(row.get("game_key", "") or ""),
            )
        )
        return games

    def _migrate_legacy_backup_roots(self, roots: Sequence[str]) -> int:
        """把旧版本留在存档树里的 .freedeckcy-bak-* 移到中央备份目录。"""
        destination_root = Path(config.DECKY_SEND_DIR) / "backups" / "legacy"
        moved = 0
        for raw in roots:
            root = os.path.realpath(os.path.expanduser(str(raw or "").strip()))
            if not root or not os.path.isdir(root):
                continue
            for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
                backup_dirs = [name for name in dirnames if ".freedeckcy-bak-" in name]
                backup_files = [name for name in filenames if ".freedeckcy-bak-" in name]
                dirnames[:] = [name for name in dirnames if name not in backup_dirs]
                for name in backup_dirs + backup_files:
                    source = os.path.join(dirpath, name)
                    if os.path.islink(source) or not os.path.exists(source):
                        continue
                    try:
                        digest = hashlib.sha1(source.encode("utf-8", "replace")).hexdigest()[:12]
                        destination_root.mkdir(parents=True, exist_ok=True)
                        destination = destination_root / f"{digest}_{name}"
                        if destination.exists():
                            continue
                        shutil.move(source, destination)
                        moved += 1
                    except Exception as exc:
                        config.logger.warning("迁移旧云存档备份失败 %s: %s", source, exc)
        return moved

    def _migrate_all_legacy_backups(self) -> int:
        if self._legacy_backup_migration_done:
            return 0
        self._legacy_backup_migration_done = True
        moved = 0
        for record in list(self.store.installed_games or []):
            try:
                roots = restore_roots(record)
            except Exception:
                continue
            moved += self._migrate_legacy_backup_roots(roots)
        if moved:
            config.logger.info("已迁移旧云存档备份到中央目录: %s", moved)
            self._prune_cloud_save_backups()
        return moved

    @staticmethod
    def _prune_cloud_save_backups(keep: int = 10) -> None:
        """保留最近 N 份云存档恢复备份，避免备份目录无限增长。"""
        root = Path(config.DECKY_SEND_DIR) / "backups"
        try:
            if not root.is_dir():
                return
            dirs = sorted(
                [
                    item for item in root.iterdir()
                    if item.is_dir() and item.name.startswith("cloud-save-")
                ],
                key=lambda item: item.stat().st_mtime,
                reverse=True,
            )
            for old in dirs[max(1, int(keep)):]:
                shutil.rmtree(old, ignore_errors=True)
        except Exception as exc:
            config.logger.warning("清理云存档备份失败: %s", exc)

    def _normalize_cloud_restore_entries(self, *, manifest: Dict[str, Any], extract_dir: str) -> List[Dict[str, Any]]:
        """从 manifest 或归档目录生成可选存档项。"""
        result: List[Dict[str, Any]] = []
        extract_root = self._normalize_existing_dir(extract_dir)
        if not extract_root:
            return result

        entries = manifest.get("entries")
        missing_entries: List[Dict[str, Any]] = []
        if isinstance(entries, list):
            for idx, item in enumerate(entries, start=1):
                if not isinstance(item, dict):
                    continue
                entry_id = str(item.get("entry_id", "") or "").strip() or f"entry_{idx}"
                entry_name = str(item.get("name", "") or item.get("entry_name", "") or "").strip() or entry_id
                rel_path = str(item.get("archive_rel_path", "") or "").strip().replace("\\", "/").strip("/")
                if not rel_path:
                    rel_path = str(item.get("relative_path", "") or "").strip().replace("\\", "/").strip("/")
                # 兼容旧 manifest：archive_rel_path 缺失/过旧时，尝试用条目名定位实际目录。
                candidates = [rel_path] if rel_path else []
                if entry_name and entry_name not in candidates:
                    candidates.append(entry_name)
                abs_path = ""
                resolved_rel = rel_path
                for candidate in candidates:
                    if not candidate:
                        continue
                    possible = os.path.realpath(os.path.join(extract_root, candidate))
                    if _is_within_dir(possible, extract_root) and os.path.exists(possible):
                        abs_path = possible
                        resolved_rel = candidate
                        break
                if not abs_path:
                    missing_entries.append(
                        {
                            "entry_id": entry_id,
                            "entry_name": entry_name,
                            "source_path": str(item.get("source_path", "") or ""),
                        }
                    )
                    continue
                result.append(
                    {
                        "entry_id": entry_id,
                        "entry_name": entry_name,
                        "archive_rel_path": resolved_rel,
                        "source_path": str(item.get("source_path", "") or ""),
                    }
                )

        if not result and missing_entries:
            # 更老的包可能把游戏目录内容直接放在归档根，manifest 只记了目录名。
            try:
                root_has_entries = bool(os.listdir(extract_root))
            except Exception:
                root_has_entries = False
            if root_has_entries:
                for item in missing_entries:
                    result.append(
                        {
                            "entry_id": item["entry_id"],
                            "entry_name": item["entry_name"],
                            "archive_rel_path": "",
                            "source_path": item["source_path"],
                        }
                    )
        if result:
            return result

        source_paths = manifest.get("source_paths")
        if isinstance(source_paths, list):
            for idx, raw in enumerate(source_paths, start=1):
                source_path = str(raw or "").strip()
                if not source_path:
                    continue
                name = os.path.basename(source_path.rstrip("/\\")).strip() or f"entry_{idx}"
                result.append(
                    {
                        "entry_id": f"entry_{idx}",
                        "entry_name": name,
                        "archive_rel_path": "",
                        "source_path": source_path,
                    }
                )

        if result:
            fallback_entries: List[Dict[str, Any]] = []
            try:
                roots = sorted(os.listdir(extract_root))
            except Exception:
                roots = []
            for idx, name in enumerate(roots, start=1):
                root_name = str(name or "").strip()
                if not root_name or root_name == "manifest.json":
                    continue
                abs_path = os.path.join(extract_root, root_name)
                if not os.path.exists(abs_path):
                    continue
                fallback_entries.append(
                    {
                        "entry_id": f"entry_{idx}",
                        "entry_name": root_name,
                        "archive_rel_path": root_name.replace("\\", "/"),
                        "source_path": "",
                    }
                )
            if fallback_entries:
                return fallback_entries

        return [
            {
                "entry_id": "entry_all",
                "entry_name": "全部存档",
                "archive_rel_path": "",
                "source_path": "",
            }
        ]

    def _extract_manifest_playtime_payload(self, manifest: Dict[str, Any]) -> Dict[str, Any]:
        """从云存档 manifest 中提取游玩时长信息。"""
        if not isinstance(manifest, dict):
            return {}

        playtime_raw = manifest.get("playtime")
        playtime = playtime_raw if isinstance(playtime_raw, dict) else {}

        seconds = max(0, _safe_int(playtime.get("seconds"), _safe_int(manifest.get("playtime_seconds"), 0)))
        sessions = max(0, _safe_int(playtime.get("sessions"), _safe_int(manifest.get("playtime_sessions"), 0)))
        last_played_at = max(
            0,
            _safe_int(playtime.get("last_played_at"), _safe_int(manifest.get("playtime_last_played_at"), 0)),
        )
        captured_at = max(
            0,
            _safe_int(playtime.get("captured_at"), _safe_int(manifest.get("playtime_captured_at"), 0)),
        )

        if seconds <= 0 and sessions <= 0 and last_played_at <= 0:
            return {}

        return {
            "seconds": seconds,
            "sessions": sessions,
            "last_played_at": last_played_at,
            "captured_at": captured_at,
        }

    async def _merge_cloud_restore_playtime(
        self,
        *,
        game_id: str,
        game_key: str,
        target_dir: str,
        manifest_playtime: Dict[str, Any],
    ) -> Dict[str, Any]:
        """将云存档中的游玩时长合并到本地记录（不降级覆盖）。"""
        payload = dict(manifest_playtime or {})
        if not payload:
            return {"merged": False, "reason": "playtime_missing", "message": "manifest 未包含游玩时长"}

        cloud_seconds = max(0, _safe_int(payload.get("seconds"), 0))
        cloud_sessions = max(0, _safe_int(payload.get("sessions"), 0))
        cloud_last_played_at = max(0, _safe_int(payload.get("last_played_at"), 0))
        if cloud_seconds <= 0 and cloud_sessions <= 0 and cloud_last_played_at <= 0:
            return {"merged": False, "reason": "playtime_empty", "message": "云端游玩时长为空"}

        target_game_id = str(game_id or "").strip()
        target_game_key = str(game_key or "").strip()
        normalized_target_dir = self._normalize_dir_path(str(target_dir or "").strip())

        record = self._find_installed_record(game_id=target_game_id, install_path=normalized_target_dir)
        if record is None and target_game_id:
            record = self._find_installed_record(game_id=target_game_id)
        if record is None and target_game_key:
            for item in list(self.store.installed_games or []):
                item_key = self._build_cloud_save_game_key(
                    str(item.game_id or "").strip(),
                    str(item.game_title or "").strip(),
                )
                if item_key == target_game_key:
                    record = item
                    break

        if record is None:
            return {"merged": False, "reason": "record_not_found", "message": "未找到本地安装记录"}

        local_seconds_before = max(0, _safe_int(record.playtime_seconds, 0))
        local_sessions_before = max(0, _safe_int(record.playtime_sessions, 0))
        local_last_played_before = max(0, _safe_int(record.playtime_last_played_at, 0))

        local_seconds_after = max(local_seconds_before, cloud_seconds)
        local_sessions_after = max(local_sessions_before, cloud_sessions)
        local_last_played_after = max(local_last_played_before, cloud_last_played_at)
        changed = (
            local_seconds_after != local_seconds_before
            or local_sessions_after != local_sessions_before
            or local_last_played_after != local_last_played_before
        )

        if not changed:
            return {
                "merged": False,
                "reason": "already_up_to_date",
                "message": "本地游玩时长不低于云端",
                "local_seconds": local_seconds_before,
                "cloud_seconds": cloud_seconds,
            }

        now_ts = _now_wall_ts()
        record.playtime_seconds = local_seconds_after
        record.playtime_sessions = local_sessions_after
        record.playtime_last_played_at = local_last_played_after
        record.updated_at = now_ts
        await asyncio.to_thread(self.store.save)
        self._invalidate_panel_cache(installed=True)
        return {
            "merged": True,
            "reason": "",
            "message": "已合并云端游玩时长",
            "local_seconds_before": local_seconds_before,
            "local_seconds_after": local_seconds_after,
            "cloud_seconds": cloud_seconds,
        }

    def _build_cloud_save_match_tokens(self, *, game_id: str, game_title: str, install_path: str) -> List[str]:
        """构建存档目录匹配词元。"""
        raw_values = [
            str(game_id or "").strip(),
            str(game_title or "").strip(),
            os.path.basename(str(install_path or "").strip()),
        ]

        token_set = set()
        for raw in raw_values:
            if not raw:
                continue
            lower = raw.lower()
            compact = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", lower)
            if len(compact) >= 3:
                token_set.add(compact)
            for part in re.split(r"[^0-9a-z\u4e00-\u9fff]+", lower):
                text = str(part or "").strip()
                if len(text) >= 2:
                    token_set.add(text)

        return sorted(token_set, key=lambda item: (-len(item), item))

    def _dedupe_existing_paths(self, paths: Sequence[str]) -> List[str]:
        """目录去重并去除被父目录覆盖的子目录。"""
        return self._dedupe_paths(paths, require_existing=True)

    def _should_keep_cloud_save_dir(
        self,
        *,
        root: str,
        current: str,
        tokens: Sequence[str],
        keywords: Sequence[str],
    ) -> bool:
        """判断当前目录是否应作为存档候选。"""
        root_dir = str(root or "").strip()
        current_dir = str(current or "").strip()
        if not root_dir or not current_dir:
            return False
        if current_dir == root_dir:
            return False

        name = os.path.basename(current_dir).lower()
        try:
            rel = os.path.relpath(current_dir, root_dir).replace("\\", "/").lower()
        except Exception:
            rel = name

        token_hit = False
        for token in list(tokens or []):
            text = str(token or "").strip().lower()
            if len(text) < 2:
                continue
            if text in name or text in rel:
                token_hit = True
                break

        keyword_hit = False
        for keyword in list(keywords or []):
            text = str(keyword or "").strip().lower()
            if len(text) < 2:
                continue
            if text in name or text in rel:
                keyword_hit = True
                break

        if not token_hit and not keyword_hit:
            return False

        try:
            with os.scandir(current_dir) as it:
                for _ in it:
                    return True
        except Exception:
            return False
        return False

    def _scan_cloud_save_paths(
        self,
        *,
        root: str,
        tokens: Sequence[str],
        keywords: Sequence[str],
    ) -> List[str]:
        """在限定深度内扫描存档候选目录。"""
        root_dir = self._normalize_existing_dir(root)
        if not root_dir:
            return []

        base_depth = root_dir.count(os.sep)
        matches: List[str] = []
        for dirpath, dirnames, _filenames in os.walk(root_dir):
            depth = max(0, dirpath.count(os.sep) - base_depth)
            if depth >= CLOUD_SAVE_SCAN_MAX_DEPTH:
                dirnames[:] = []

            if self._should_keep_cloud_save_dir(
                root=root_dir,
                current=dirpath,
                tokens=tokens,
                keywords=keywords,
            ):
                matches.append(dirpath)
                if len(matches) >= CLOUD_SAVE_SCAN_MAX_MATCHES:
                    break

        return self._dedupe_existing_paths(matches)

    def _collect_cloud_save_paths_from_proton(
        self,
        *,
        compat_user_dir: str,
        tokens: Sequence[str],
    ) -> Tuple[List[str], Dict[str, Any]]:
        """从 Proton 前缀白名单目录采集存档路径。"""
        root = self._normalize_existing_dir(compat_user_dir)
        diagnostics: Dict[str, Any] = {"compat_user_dir": root, "scanned_bases": [], "matched": []}
        if not root:
            diagnostics["reason"] = "compat_user_dir_missing"
            return [], diagnostics

        collected: List[str] = []
        for parts in CLOUD_SAVE_PROTON_BASE_DIRS:
            base = os.path.join(root, *parts)
            if not os.path.isdir(base):
                continue
            diagnostics["scanned_bases"].append(base)
            collected.extend(self._scan_cloud_save_paths(root=base, tokens=tokens, keywords=()))

        merged = self._dedupe_existing_paths(collected)
        diagnostics["matched"] = list(merged)
        if not merged:
            diagnostics["reason"] = "save_path_not_found"
        return merged, diagnostics

    def _collect_cloud_save_paths_from_install(
        self,
        *,
        install_path: str,
        tokens: Sequence[str],
    ) -> Tuple[List[str], Dict[str, Any]]:
        """在安装目录白名单兜底采集存档路径。"""
        root = self._normalize_existing_dir(install_path)
        diagnostics: Dict[str, Any] = {
            "install_path": root,
            "keywords": list(CLOUD_SAVE_INSTALL_FALLBACK_DIRS),
            "matched": [],
        }
        if not root:
            diagnostics["reason"] = "install_path_missing"
            return [], diagnostics

        collected = self._scan_cloud_save_paths(
            root=root,
            tokens=tokens,
            keywords=CLOUD_SAVE_INSTALL_FALLBACK_DIRS,
        )
        diagnostics["matched"] = list(collected)
        if not collected:
            diagnostics["reason"] = "save_path_not_found"
        return collected, diagnostics

    async def _collect_cloud_save_candidates(self) -> Tuple[List[Dict[str, Any]], Dict[str, Any]]:
        """基于已安装记录构建云存档候选。"""
        records = list(self.store.installed_games or [])
        records.sort(key=lambda item: int(item.updated_at or 0), reverse=True)

        try:
            manifest_data = await asyncio.to_thread(load_manifest, self.plugin_dir)
        except Exception as exc:
            manifest_data = {}
            config.logger.warning("Ludusavi 清单加载失败: %s", exc)

        candidates: List[Dict[str, Any]] = []
        ignored: List[Dict[str, Any]] = []
        dedupe_keys = set()
        shared_emulator_saves = set()

        for record in records:
            game_id = str(record.game_id or "").strip()
            game_title = str(record.game_title or "").strip() or "未命名游戏"
            install_path = self._normalize_existing_dir(str(record.install_path or "").strip())
            if not install_path:
                ignored.append(
                    {
                        "game_id": game_id,
                        "game_title": game_title,
                        "reason": "install_path_missing",
                    }
                )
                continue

            dedupe_key = f"{game_id}|{install_path}"
            if dedupe_key in dedupe_keys:
                continue
            dedupe_keys.add(dedupe_key)

            game_key = self._build_cloud_save_game_key(game_id, game_title)
            tokens = self._build_cloud_save_match_tokens(
                game_id=game_id,
                game_title=game_title,
                install_path=install_path,
            )

            platform = str(record.platform or "pc").strip().lower() or "pc"
            if platform != "pc" and not bool(getattr(self.store.settings, "cloud_save_include_emulators", True)):
                ignored.append(
                    {
                        "game_id": game_id,
                        "game_title": game_title,
                        "reason": "emulator_saves_disabled",
                    }
                )
                continue
            if platform != "pc":
                emulator_result = await asyncio.to_thread(collect_emulator_save_paths, record)
                signature = tuple(emulator_result.paths)
                if emulator_result.paths and not emulator_result.per_game:
                    if signature in shared_emulator_saves:
                        ignored.append(
                            {
                                "game_id": game_id,
                                "game_title": game_title,
                                "reason": "emulator_saves_shared",
                            }
                        )
                        continue
                    shared_emulator_saves.add(signature)
                playtime = self._snapshot_record_playtime(record)
                candidates.append(
                    {
                        "game_id": game_id,
                        "game_title": game_title,
                        "game_key": game_key,
                        "install_path": install_path,
                        "source_paths": list(emulator_result.paths),
                        "source_strategy": "emulator_saves",
                        "skip_reason": "" if emulator_result.paths else emulator_result.reason,
                        "playtime": {
                            "seconds": max(0, _safe_int(playtime.get("seconds"), 0)),
                            "sessions": max(0, _safe_int(playtime.get("sessions"), 0)),
                            "last_played_at": max(0, _safe_int(playtime.get("last_played_at"), 0)),
                            "captured_at": _now_wall_ts(),
                        },
                        "diagnostics": {"emulator_saves": emulator_result.to_dict()},
                    }
                )
                continue

            shortcut_result: Dict[str, Any] = {}
            compat_user_dir = ""
            if game_id:
                try:
                    shortcut_result = await asyncio.to_thread(resolve_tianyi_shortcut_sync, game_id=game_id)
                except Exception as exc:
                    shortcut_result = {"ok": False, "message": str(exc)}
                compat_user_dir = self._normalize_existing_dir(str(shortcut_result.get("compat_user_dir", "") or ""))
            else:
                shortcut_result = {"ok": False, "message": "game_id_missing"}

            app_id = _safe_int(shortcut_result.get("appid_unsigned"), 0)
            manifest_key = ""
            manifest_paths: List[str] = []
            if compat_user_dir and manifest_data:
                manifest_key, manifest_info = match_manifest(
                    manifest_data,
                    titles=[game_title, os.path.basename(install_path)],
                    app_id=app_id,
                )
                if manifest_info:
                    manifest_paths = await asyncio.to_thread(
                        resolve_manifest_paths,
                        manifest_info,
                        prefix_dir=compat_user_dir,
                        install_dir=install_path,
                    )

            source_paths: List[str] = []
            source_strategy = ""
            skip_reason = ""
            diagnostics: Dict[str, Any] = {
                "tokens": list(tokens),
                "install_path": install_path,
                "shortcut": {
                    "ok": bool(shortcut_result.get("ok")),
                    "message": str(shortcut_result.get("message", "") or ""),
                    "appid_unsigned": _safe_int(shortcut_result.get("appid_unsigned"), 0),
                    "compat_user_dir": str(shortcut_result.get("compat_user_dir", "") or ""),
                },
            }

            if compat_user_dir:
                source_paths, proton_diag = self._collect_cloud_save_paths_from_proton(
                    compat_user_dir=compat_user_dir,
                    tokens=tokens,
                )
                diagnostics["proton_scan"] = proton_diag
                source_strategy = "proton_prefix"
                if manifest_paths:
                    source_paths = self._dedupe_existing_paths([*manifest_paths, *source_paths])
                    source_strategy = "ludusavi" if not proton_diag.get("matched") else "ludusavi+proton"
                if not source_paths:
                    skip_reason = "save_path_not_found"
            else:
                source_paths, fallback_diag = self._collect_cloud_save_paths_from_install(
                    install_path=install_path,
                    tokens=tokens,
                )
                diagnostics["fallback_scan"] = fallback_diag
                source_strategy = "install_fallback"
                if not source_paths:
                    skip_reason = "prefix_unresolved"

            diagnostics["ludusavi"] = {
                "matched": manifest_key,
                "path_count": len(manifest_paths),
            }

            playtime = self._snapshot_record_playtime(record)

            candidates.append(
                {
                    "game_id": game_id,
                    "game_title": game_title,
                    "game_key": game_key,
                    "install_path": install_path,
                    "source_paths": list(source_paths),
                    "source_strategy": source_strategy,
                    "skip_reason": skip_reason,
                    "playtime": {
                        "seconds": max(0, _safe_int(playtime.get("seconds"), 0)),
                        "sessions": max(0, _safe_int(playtime.get("sessions"), 0)),
                        "last_played_at": max(0, _safe_int(playtime.get("last_played_at"), 0)),
                        "captured_at": _now_wall_ts(),
                    },
                    "diagnostics": diagnostics,
                }
            )

        diagnostics = {
            "installed_total": len(records),
            "candidate_total": len(candidates),
            "ignored_total": len(ignored),
            "ignored": ignored,
        }
        return candidates, diagnostics

    async def _download_and_extract_cloud_restore_version(
        self,
        *,
        cookie: str,
        game_key: str,
        version_name: str,
    ) -> Dict[str, Any]:
        """下载并解压指定云存档版本，返回清单与临时路径。"""
        normalized_key = str(game_key or "").strip()
        normalized_version = str(version_name or "").strip()
        if not normalized_key:
            raise TianyiApiError("缺少 game_key")
        if not normalized_version or not normalized_version.lower().endswith(".7z"):
            raise TianyiApiError("版本文件无效，仅支持 .7z")

        listed = await list_cloud_archives(cookie=cookie, remote_folder_parts=[normalized_key])
        files = listed.get("files")
        if not isinstance(files, list):
            files = []

        target_file: Dict[str, Any] = {}
        for item in files:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "") or "").strip()
            if name == normalized_version:
                target_file = dict(item)
                break
        if not target_file:
            raise TianyiApiError("未找到指定版本，请刷新后重试")

        file_id = str(target_file.get("file_id", "") or "").strip()
        if not file_id:
            raise TianyiApiError("云端版本缺少 file_id")

        temp_dir = tempfile.mkdtemp(prefix=f"freedeckcy_cloudrestore_{normalized_key}_")
        archive_path = os.path.join(temp_dir, normalized_version)
        extract_dir = os.path.join(temp_dir, "extracted")
        manifest_path = os.path.join(extract_dir, "manifest.json")
        os.makedirs(extract_dir, exist_ok=True)
        try:
            await download_cloud_archive(
                cookie=cookie,
                file_id=file_id,
                local_file_path=archive_path,
            )
            await asyncio.to_thread(self.seven_zip.extract_archive, archive_path, extract_dir)

            manifest: Dict[str, Any] = {}
            if os.path.isfile(manifest_path):
                try:
                    with open(manifest_path, "r", encoding="utf-8") as fp:
                        loaded = json.load(fp)
                    if isinstance(loaded, dict):
                        manifest = loaded
                except Exception:
                    manifest = {}

            entries = self._normalize_cloud_restore_entries(manifest=manifest, extract_dir=extract_dir)
            return {
                "temp_dir": temp_dir,
                "archive_path": archive_path,
                "extract_dir": extract_dir,
                "manifest_path": manifest_path,
                "manifest": manifest,
                "entries": entries,
                "version_name": normalized_version,
                "game_key": normalized_key,
                "file_id": file_id,
                "cloud_list": listed,
            }
        except Exception:
            self._cleanup_cloud_save_temp_paths([temp_dir])
            raise

    def _resolve_cloud_restore_target_candidates(
        self,
        *,
        game_id: str,
        game_key: str,
        game_title: str,
        entries: Sequence[Dict[str, Any]] = (),
    ) -> Dict[str, Any]:
        """为恢复流程解析当前可用目标目录候选。"""
        records = list(self.store.installed_games or [])
        matched_records: List[TianyiInstalledGame] = []
        for record in records:
            record_game_id = str(record.game_id or "").strip()
            record_title = str(record.game_title or "").strip() or "未命名游戏"
            record_key = self._build_cloud_save_game_key(record_game_id, record_title)
            if game_id and record_game_id and game_id == record_game_id:
                matched_records.append(record)
                continue
            if game_key and record_key and game_key == record_key:
                matched_records.append(record)
                continue

        matched_records.sort(key=lambda item: int(item.updated_at or 0), reverse=True)

        candidates: List[str] = []
        diagnostics: Dict[str, Any] = {
            "matched_records": [],
            "proton_scans": [],
            "fallback_scans": [],
        }

        for record in matched_records:
            install_path = self._normalize_existing_dir(str(record.install_path or "").strip())
            if not install_path:
                continue

            record_game_id = str(record.game_id or "").strip() or str(game_id or "").strip()
            record_title = str(record.game_title or "").strip() or str(game_title or "").strip() or "未命名游戏"
            tokens = self._build_cloud_save_match_tokens(
                game_id=record_game_id,
                game_title=record_title,
                install_path=install_path,
            )

            shortcut_result: Dict[str, Any] = {}
            compat_user_dir = ""
            if record_game_id:
                try:
                    shortcut_result = resolve_tianyi_shortcut_sync(game_id=record_game_id)
                except Exception as exc:
                    shortcut_result = {"ok": False, "message": str(exc)}
                compat_user_dir = self._normalize_existing_dir(str(shortcut_result.get("compat_user_dir", "") or ""))

            diagnostics["matched_records"].append(
                {
                    "game_id": record_game_id,
                    "game_title": record_title,
                    "install_path": install_path,
                    "shortcut": {
                        "ok": bool(shortcut_result.get("ok")),
                        "message": str(shortcut_result.get("message", "") or ""),
                        "appid_unsigned": _safe_int(shortcut_result.get("appid_unsigned"), 0),
                        "compat_user_dir": str(shortcut_result.get("compat_user_dir", "") or ""),
                    },
                }
            )

            if compat_user_dir:
                paths, proton_diag = self._collect_cloud_save_paths_from_proton(
                    compat_user_dir=compat_user_dir,
                    tokens=tokens,
                )
                diagnostics["proton_scans"].append(proton_diag)
                candidates.extend(paths)

                inferred_candidates: List[str] = []
                for entry in list(entries or []):
                    if not isinstance(entry, dict):
                        continue
                    source_path = str(entry.get("source_path", "") or "").strip()
                    archive_rel_path = str(entry.get("archive_rel_path", "") or "").strip().replace("\\", "/").strip("/")
                    relative = self._extract_proton_relative_path(
                        source_path=source_path,
                        archive_rel_path=archive_rel_path,
                    )
                    if not relative:
                        continue
                    inferred_candidates.append(
                        os.path.join(compat_user_dir, *[part for part in relative.split("/") if part]),
                    )

                if inferred_candidates:
                    candidates.extend(inferred_candidates)
                    diagnostics.setdefault("inferred_candidates", [])
                    diagnostics["inferred_candidates"].extend(
                        self._dedupe_paths(inferred_candidates, require_existing=False),
                    )
            else:
                paths, fallback_diag = self._collect_cloud_save_paths_from_install(
                    install_path=install_path,
                    tokens=tokens,
                )
                diagnostics["fallback_scans"].append(fallback_diag)
                candidates.extend(paths)

        merged = self._dedupe_paths(candidates, require_existing=False)
        diagnostics["candidate_count"] = len(merged)
        diagnostics["candidates"] = list(merged)
        return {
            "candidates": merged,
            "diagnostics": diagnostics,
        }

    def _format_restore_rel_path(self, dst_file: str, *roots: str) -> str:
        """把恢复目标格式化为稳定、安全的相对路径（优先相对恢复根目录）。"""
        raw_target = str(dst_file or "").strip()
        if not raw_target:
            return ""
        target = os.path.realpath(os.path.expanduser(raw_target))
        for raw_root in roots:
            root = self._normalize_dir_path(str(raw_root or "").strip())
            if not root or not target:
                continue
            if not _is_within_dir(target, root):
                continue
            try:
                relative = os.path.relpath(target, root)
            except Exception:
                continue
            relative = str(relative or "").replace("\\", "/").strip("/")
            if relative and relative != "." and not relative.startswith("../"):
                return relative
        fallback = raw_target.replace("\\", "/").rstrip("/")
        return os.path.basename(fallback)

    def _restore_path_stats(self, path: str) -> Tuple[int, int, bool]:
        """读取恢复相关文件的大小与 mtime（Unix 秒）；失败返回 (0, 0, False)。"""
        try:
            stat = os.stat(path)
        except OSError:
            return 0, 0, False
        return (
            max(0, _safe_int(getattr(stat, "st_size", 0), 0)),
            max(0, _safe_int(getattr(stat, "st_mtime", 0), 0)),
            True,
        )

    def _build_restore_conflict_detail(
        self,
        *,
        src_file: str,
        dst_file: str,
        rel_path: str,
    ) -> Dict[str, Any]:
        """构建单个恢复冲突 / 跳过 / 保留两份明细。"""
        local_exists = os.path.exists(dst_file)
        cloud_exists = os.path.isfile(src_file)
        local_size, local_mtime, _local_ok = (
            self._restore_path_stats(dst_file) if local_exists else (0, 0, False)
        )
        cloud_size, cloud_mtime, _cloud_ok = (
            self._restore_path_stats(src_file) if cloud_exists else (0, 0, False)
        )
        return {
            "rel_path": str(rel_path or ""),
            "local_size": max(0, local_size),
            "local_mtime": max(0, local_mtime),
            "cloud_size": max(0, cloud_size),
            "cloud_mtime": max(0, cloud_mtime),
            "local_exists": bool(local_exists),
            "cloud_exists": bool(cloud_exists),
        }

    def _build_restore_copy_plan(
        self,
        *,
        extract_dir: str,
        entries: Sequence[Dict[str, Any]],
        selected_entry_ids: Sequence[str],
        target_dir: str,
        entry_target_dirs: Optional[Dict[str, str]] = None,
    ) -> Dict[str, Any]:
        """将所选存档项映射为复制计划。"""
        extract_root = self._normalize_existing_dir(extract_dir)
        target_root = self._normalize_dir_path(target_dir)
        if not extract_root:
            raise ValueError("解压目录不存在")
        has_entry_targets = isinstance(entry_target_dirs, dict) and bool(entry_target_dirs)
        if not target_root and not has_entry_targets:
            raise ValueError("目标目录无效")

        selected = {str(item or "").strip() for item in list(selected_entry_ids or []) if str(item or "").strip()}
        if not selected:
            raise ValueError("未选择任何存档项")

        normalized_entries = [dict(item) for item in list(entries or []) if isinstance(item, dict)]
        selected_entries = [item for item in normalized_entries if str(item.get("entry_id", "") or "") in selected]
        if not selected_entries:
            raise ValueError("未匹配到所选存档项")

        copy_pairs: List[Tuple[str, str]] = []
        copy_pair_meta: List[Dict[str, Any]] = []
        plan_items: List[Dict[str, Any]] = []
        for entry in selected_entries:
            entry_id = str(entry.get("entry_id", "") or "").strip()
            entry_name = str(entry.get("entry_name", "") or entry_id).strip() or entry_id
            rel_path = str(entry.get("archive_rel_path", "") or "").strip().replace("\\", "/").strip("/")
            entry_root = os.path.realpath(os.path.join(extract_root, rel_path)) if rel_path else extract_root
            if not _is_within_dir(entry_root, extract_root):
                continue
            if not os.path.exists(entry_root):
                continue

            preferred_target = ""
            if isinstance(entry_target_dirs, dict):
                preferred_target = str(entry_target_dirs.get(entry_id, "") or "").strip()
            entry_target_root = self._normalize_dir_path(preferred_target) or target_root
            if not entry_target_root:
                continue

            pairs_for_entry: List[Tuple[str, str]] = []
            rels_for_entry: List[str] = []
            if os.path.isfile(entry_root):
                if os.path.basename(entry_root) == "manifest.json":
                    continue
                dest = os.path.join(entry_target_root, os.path.basename(entry_root))
                pairs_for_entry.append((entry_root, dest))
                rels_for_entry.append(self._format_restore_rel_path(dest, target_root, entry_target_root))
            else:
                # 目录型存档：按游戏拆分的目录（SAVEDATA/<TITLEID>、title/<hi>/<lo>）
                # 需要恢复出 entry_name 这一层；共享根（memcards）则直接回填内容。
                target_basename = os.path.basename(os.path.normpath(entry_target_root))
                restore_root = entry_target_root
                if entry_name and entry_name != target_basename:
                    restore_root = os.path.realpath(os.path.join(entry_target_root, entry_name))
                if not _is_within_dir(restore_root, entry_target_root):
                    continue
                for dirpath, _dirnames, filenames in os.walk(entry_root):
                    for filename in filenames:
                        if filename == "manifest.json":
                            continue
                        src_file = os.path.join(dirpath, filename)
                        rel_file = os.path.relpath(src_file, entry_root)
                        dst_file = os.path.realpath(os.path.join(restore_root, rel_file))
                        if not _is_within_dir(dst_file, restore_root):
                            continue
                        pairs_for_entry.append((src_file, dst_file))
                        rels_for_entry.append(
                            self._format_restore_rel_path(dst_file, target_root, entry_target_root)
                        )

            if not pairs_for_entry:
                continue
            for pair, rel_path in zip(pairs_for_entry, rels_for_entry):
                copy_pairs.append(pair)
                copy_pair_meta.append({"rel_path": rel_path, "entry_id": entry_id})
            plan_items.append(
                {
                    "entry_id": entry_id,
                    "entry_name": entry_name,
                    "file_count": len(pairs_for_entry),
                    "target_dir": entry_target_root,
                }
            )

        if not copy_pairs:
            raise ValueError("选中的存档项没有可恢复文件")

        # 逐文件冲突探测：以 realpath 去重，保留大小/mtime/存在性明细（总量不受明细上限影响）。
        conflict_seen: Dict[str, Tuple[str, str, Dict[str, Any]]] = {}
        for (src_file, dst_file), meta in zip(copy_pairs, copy_pair_meta):
            if not os.path.exists(dst_file):
                continue
            key = os.path.normcase(os.path.realpath(dst_file))
            if key not in conflict_seen:
                conflict_seen[key] = (src_file, dst_file, meta)
        conflict_rows = [
            self._build_restore_conflict_detail(
                src_file=src_file,
                dst_file=dst_file,
                rel_path=str(meta.get("rel_path", "") or ""),
            )
            for src_file, dst_file, meta in conflict_seen.values()
        ]
        conflict_rows.sort(key=lambda row: str(row.get("rel_path", "") or ""))
        dedup_conflicts = sorted(
            {os.path.realpath(dst_file) for _src_file, dst_file, _meta in conflict_seen.values()}
        )

        return {
            "copy_pairs": copy_pairs,
            "copy_pair_meta": copy_pair_meta,
            "plan_items": plan_items,
            "conflict_count": len(dedup_conflicts),
            "conflict_samples": dedup_conflicts[:CLOUD_SAVE_RESTORE_CONFLICT_SAMPLES],
            "conflicts": conflict_rows[:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT],
        }

    def _compute_common_working_dir(self, paths: Sequence[str]) -> str:
        """计算 7z 工作目录。"""
        normalized = [
            os.path.realpath(os.path.expanduser(str(item or "").strip()))
            for item in list(paths or [])
            if str(item or "").strip()
        ]
        if not normalized:
            raise ValueError("缺少待打包路径")
        # 单个目录存档：以父目录为工作目录，归档内保留目录名（PSP/PS3/3DS 恢复需要）。
        if len(normalized) == 1 and os.path.isdir(normalized[0]):
            parent = os.path.dirname(normalized[0])
            if parent and os.path.isdir(parent):
                return parent

        try:
            common = os.path.commonpath(normalized)
        except Exception:
            common = ""
        if common and os.path.isdir(common):
            return common

        first = normalized[0]
        if os.path.isdir(first):
            return first
        parent = os.path.dirname(first)
        if parent and os.path.isdir(parent):
            return parent
        raise ValueError("无法确定打包工作目录")
