"""Save Vault 域：存档快照索引、备份导出/检查/恢复计划。

从 tianyi_service.TianyiService 拆出的 Save Vault 域（P0 渐进拆分，阶段 4F）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import json
import os
import uuid
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import backup_migrate
import config
import save_vault
from cloud_path_flow import CLOUD_SAVE_INSTALL_FALLBACK_DIRS, CLOUD_SAVE_SCAN_MAX_DEPTH
from emulator_saves import collect_emulator_save_paths
from service_common import _now_wall_ts, _safe_int
from tianyi_store import TianyiInstalledGame

class SaveVaultFlowMixin:
    """Save Vault 编排；由 TianyiService 继承。"""

    def _flatten_save_source_paths(
        self, source_paths: Any, *, max_files: int = 0
    ) -> Tuple[List[str], Dict[str, Any]]:
        """把存档候选目录/文件展开为普通文件列表（不跟随符号链接）。"""
        limit = max_files if max_files and max_files > 0 else save_vault.MAX_FILES_PER_SNAPSHOT
        files: List[str] = []
        seen: set = set()
        errors: List[str] = []
        checked = 0

        def _add_file(path: str) -> None:
            real = os.path.realpath(path)
            if not real or real in seen:
                return
            if os.path.islink(path) or os.path.islink(real):
                return
            if not os.path.isfile(real):
                return
            seen.add(real)
            files.append(real)

        for raw in list(source_paths or []):
            if len(files) >= limit:
                break
            checked += 1
            try:
                path = str(raw or "").strip()
                if not path:
                    continue
                real = os.path.realpath(os.path.expanduser(path))
                if not real:
                    continue
                if os.path.islink(os.path.expanduser(path)) or os.path.islink(real):
                    continue
                if os.path.isfile(real):
                    _add_file(real)
                    continue
                if not os.path.isdir(real):
                    continue
                base_depth = real.count(os.sep)
                for dirpath, dirnames, filenames in os.walk(real, followlinks=False):
                    if len(files) >= limit:
                        break
                    depth = max(0, dirpath.count(os.sep) - base_depth)
                    if depth >= CLOUD_SAVE_SCAN_MAX_DEPTH:
                        dirnames[:] = []
                    dirnames[:] = sorted(
                        name
                        for name in dirnames
                        if not name.startswith(".")
                        and not os.path.islink(os.path.join(dirpath, name))
                    )
                    for name in sorted(filenames):
                        if name.startswith("."):
                            continue
                        if len(files) >= limit:
                            break
                        _add_file(os.path.join(dirpath, name))
            except Exception as exc:
                if len(errors) < 20:
                    errors.append(f"{raw}: {exc}")
        files.sort()
        return files[:limit], {
            "checked_sources": checked,
            "file_count": len(files[:limit]),
            "truncated": len(files) >= limit,
            "errors": errors,
        }

    def _build_save_vault_entries(
        self, files: Sequence[str]
    ) -> Tuple[List[Dict[str, Any]], str, Dict[str, Any]]:
        """把文件列表转成 save_vault 快照条目（相对公共基目录 + 大小/哈希）。"""
        usable: List[str] = []
        for raw in list(files or []):
            path = str(raw or "").strip()
            if not path:
                continue
            real = os.path.realpath(os.path.expanduser(path))
            if real and os.path.isfile(real):
                usable.append(real)
        if not usable:
            return [], "", {"file_count": 0, "skipped": 0, "hashed": 0}

        directories = [os.path.dirname(path) for path in usable]
        try:
            base = os.path.commonpath(directories)
        except (OSError, ValueError):
            base = os.path.dirname(usable[0])

        entries: List[Dict[str, Any]] = []
        skipped = 0
        hashed = 0
        for path in usable:
            try:
                rel_path = os.path.relpath(path, base).replace(os.sep, "/")
                if not rel_path or rel_path == "." or rel_path.startswith("../"):
                    skipped += 1
                    continue
                size_bytes = max(0, int(os.path.getsize(path)))
                sha256 = ""
                if size_bytes <= save_vault.MAX_HASH_BYTES:
                    sha256 = self._file_sha256(path)
                    hashed += 1
                entries.append(
                    {"path": rel_path, "size_bytes": size_bytes, "sha256": sha256}
                )
            except OSError:
                skipped += 1
        return entries, base, {"file_count": len(entries), "skipped": skipped, "hashed": hashed}

    async def _discover_save_source_paths(
        self, record: TianyiInstalledGame
    ) -> Tuple[List[str], str, Dict[str, Any]]:
        """发现某个已安装游戏的存档文件/目录候选（best-effort）。"""
        platform = str(record.platform or "pc").strip().lower() or "pc"
        diagnostics: Dict[str, Any] = {"platform": platform}
        source_paths: List[str] = []
        strategy = ""

        if platform != "pc":
            try:
                emulator_result = await asyncio.to_thread(collect_emulator_save_paths, record)
                source_paths = list(emulator_result.paths or [])
                strategy = "emulator_saves"
                diagnostics["emulator_saves"] = emulator_result.to_dict()
            except Exception as exc:
                diagnostics["emulator_saves_error"] = str(exc)

        if not source_paths and platform == "pc":
            try:
                candidates, candidates_diagnostics = await self._collect_cloud_save_candidates()
                diagnostics["cloud_candidates"] = candidates_diagnostics
                target_game_id = str(record.game_id or "").strip()
                target_install_path = self._normalize_dir_path(str(record.install_path or ""))
                for candidate in candidates:
                    if not isinstance(candidate, Mapping):
                        continue
                    same_game = bool(
                        target_game_id
                        and str(candidate.get("game_id") or "").strip() == target_game_id
                    )
                    same_path = bool(
                        target_install_path
                        and self._normalize_dir_path(str(candidate.get("install_path") or ""))
                        == target_install_path
                    )
                    if not same_game and not same_path:
                        continue
                    source_paths = list(candidate.get("source_paths") or [])
                    strategy = str(candidate.get("source_strategy") or "cloud_candidates")
                    diagnostics["cloud_candidate"] = {
                        "game_id": str(candidate.get("game_id") or ""),
                        "game_title": str(candidate.get("game_title") or ""),
                        "source_strategy": strategy,
                        "skip_reason": str(candidate.get("skip_reason") or ""),
                    }
                    break
            except Exception as exc:
                diagnostics["cloud_candidates_error"] = str(exc)

        install_path = str(record.install_path or "").strip()
        if not source_paths and install_path:
            try:
                normalized_install = self._normalize_existing_dir(install_path)
                if normalized_install:
                    tokens = self._build_cloud_save_match_tokens(
                        game_id=str(record.game_id or ""),
                        game_title=str(record.game_title or ""),
                        install_path=normalized_install,
                    )
                    direct_paths: List[str] = []
                    for name in CLOUD_SAVE_INSTALL_FALLBACK_DIRS:
                        candidate_path = self._normalize_existing_dir(
                            os.path.join(normalized_install, name)
                        )
                        if candidate_path:
                            direct_paths.append(candidate_path)
                    scanned, scan_diagnostics = await asyncio.to_thread(
                        self._collect_cloud_save_paths_from_install,
                        install_path=normalized_install,
                        tokens=tokens,
                    )
                    source_paths = self._dedupe_existing_paths([*direct_paths, *scanned])
                    strategy = "install_fallback"
                    diagnostics["install_fallback"] = scan_diagnostics
            except Exception as exc:
                diagnostics["install_fallback_error"] = str(exc)

        if source_paths:
            source_paths = self._dedupe_existing_paths(source_paths)
        diagnostics["source_paths"] = list(source_paths[:32])
        return source_paths, strategy, diagnostics

    def _append_save_vault_empty_snapshot(
        self,
        root: str,
        game_id: str,
        reason: str,
        manifest: Dict[str, Any],
        now: int,
    ) -> Dict[str, Any]:
        """无存档文件时手工写入一个空快照（add_snapshot 不允许空文件列表）。"""
        target_game_id = str(game_id or "").strip()[: save_vault.MAX_GAME_ID_LENGTH]
        if not target_game_id:
            raise ValueError("game_id 不能为空")
        snapshot: Dict[str, Any] = {
            "id": uuid.uuid4().hex,
            "created_at": max(0, int(now)),
            "reason": str(reason or save_vault.DEFAULT_REASON)[: save_vault.MAX_REASON_LENGTH],
            "source": save_vault.DEFAULT_SOURCE,
            "size_bytes": 0,
            "files": [],
        }
        if isinstance(manifest, Mapping) and manifest:
            try:
                snapshot["manifest"] = json.loads(json.dumps(dict(manifest), ensure_ascii=False))
            except (TypeError, ValueError):
                pass
        store = save_vault.load_store(root)
        games = store.setdefault("games", {})
        raw_game = games.get(target_game_id)
        snapshots = (
            list(raw_game.get("snapshots") or [])
            if isinstance(raw_game, Mapping)
            else []
        )
        snapshots.append(snapshot)
        if len(snapshots) > save_vault.MAX_SNAPSHOTS_PER_GAME:
            snapshots.sort(
                key=lambda item: (
                    max(0, _safe_int(item.get("created_at"), 0)),
                    str(item.get("id") or ""),
                )
            )
            snapshots = snapshots[-save_vault.MAX_SNAPSHOTS_PER_GAME :]
        games[target_game_id] = {"snapshots": snapshots}
        save_vault.save_store(root, store)
        return dict(snapshot)

    @staticmethod
    def _save_vault_snapshot_view(snapshot: Any) -> Dict[str, Any]:
        """快照列表用的精简视图（不含完整文件清单）。"""
        raw = snapshot if isinstance(snapshot, Mapping) else {}
        files = raw.get("files")
        file_list = list(files) if isinstance(files, list) else []
        manifest = raw.get("manifest")
        return {
            "id": str(raw.get("id") or ""),
            "created_at": max(0, _safe_int(raw.get("created_at"), 0)),
            "reason": str(raw.get("reason") or ""),
            "source": str(raw.get("source") or ""),
            "size_bytes": max(0, _safe_int(raw.get("size_bytes"), 0)),
            "file_count": len(file_list),
            "manifest": dict(manifest) if isinstance(manifest, Mapping) else {},
        }

    async def create_save_vault_snapshot(
        self, game_id: str, reason: str = "manual"
    ) -> Dict[str, Any]:
        """为已安装游戏创建本地存档快照索引（不复制/不写入存档文件）。

        存档候选优先复用 ``emulator_saves`` / 云存档收集链路（Ludusavi 清单与
        Proton 前缀扫描），失败时回退安装目录常见存档子目录；没有发现任何文件
        时仍创建空快照并说明原因。
        """
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        record = self._find_installed_record(game_id=target)
        if record is None:
            raise ValueError("未找到已安装游戏记录，无法创建存档快照")

        clean_reason = (
            " ".join(str(reason or save_vault.DEFAULT_REASON).split())[
                : save_vault.MAX_REASON_LENGTH
            ]
            or save_vault.DEFAULT_REASON
        )
        source_paths, strategy, diagnostics = await self._discover_save_source_paths(record)
        files, flatten_diagnostics = await asyncio.to_thread(
            self._flatten_save_source_paths, source_paths
        )
        entries, base, entries_diagnostics = await asyncio.to_thread(
            self._build_save_vault_entries, files
        )
        now = _now_wall_ts()
        record_game_id = str(record.game_id or target).strip()
        manifest: Dict[str, Any] = {
            "base": base,
            "strategy": strategy,
            "file_count": len(entries),
            "created_at": now,
            "record": {
                "game_id": record_game_id,
                "game_title": str(record.game_title or ""),
                "platform": str(record.platform or "pc"),
                "emulator": str(record.emulator or ""),
                "install_path": str(record.install_path or ""),
                "rom_path": str(record.rom_path or ""),
            },
            "source_paths": list(source_paths[:32]),
        }

        root = self._save_vault_root()
        if entries:
            try:
                snapshot = await asyncio.to_thread(
                    save_vault.add_snapshot,
                    root,
                    record_game_id,
                    entries,
                    reason=clean_reason,
                    source="local",
                    manifest=manifest,
                    now=now,
                )
            except ValueError as exc:
                raise ValueError(f"创建存档快照失败：{exc}") from exc
            message = f"已创建本地存档快照（{len(entries)} 个文件，仅索引元数据，不复制文件）"
        else:
            manifest["note"] = "no_save_files"
            try:
                snapshot = await asyncio.to_thread(
                    self._append_save_vault_empty_snapshot,
                    root,
                    record_game_id,
                    clean_reason,
                    manifest,
                    now,
                )
            except (ValueError, OSError) as exc:
                raise ValueError(f"创建存档快照失败：{exc}") from exc
            message = "未发现可快照的存档文件，已创建空快照（不会复制任何文件）"

        return {
            "game_id": record_game_id,
            "game_title": str(record.game_title or ""),
            "snapshot": snapshot,
            "snapshot_id": str(snapshot.get("id") or ""),
            "file_count": len(snapshot.get("files") or []),
            "total_size_bytes": max(0, _safe_int(snapshot.get("size_bytes"), 0)),
            "base": base,
            "strategy": strategy,
            "source_paths": list(source_paths[:32]),
            "diagnostics": {
                **diagnostics,
                "flatten": flatten_diagnostics,
                "entries": entries_diagnostics,
            },
            "message": message,
        }

    async def list_save_vault(self, game_id: str = "") -> Dict[str, Any]:
        """列出某个游戏或全部游戏的本地存档快照索引。"""
        root = self._save_vault_root()
        target = str(game_id or "").strip()

        def _read() -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
            if target:
                return save_vault.list_snapshots(root, target), []
            store = save_vault.load_store(root)
            games = store.get("games") if isinstance(store, Mapping) else {}
            rows: List[Dict[str, Any]] = []
            if isinstance(games, Mapping):
                for raw_key in sorted(str(key) for key in games.keys()):
                    snapshots = save_vault.list_snapshots(root, raw_key)
                    rows.append(
                        {
                            "game_id": raw_key,
                            "snapshot_count": len(snapshots),
                            "latest": (
                                self._save_vault_snapshot_view(snapshots[0])
                                if snapshots
                                else None
                            ),
                        }
                    )
            return [], rows

        try:
            snapshots, rows = await asyncio.to_thread(_read)
        except Exception as exc:
            raise ValueError(f"读取本地存档索引失败：{exc}") from exc

        if target:
            items = [self._save_vault_snapshot_view(item) for item in snapshots]
            return {
                "game_id": target,
                "total": len(items),
                "items": items,
                "message": "" if items else "该游戏还没有本地存档快照",
            }
        return {
            "game_id": "",
            "total": len(rows),
            "items": rows,
            "message": "" if rows else "还没有任何本地存档快照",
        }

    async def list_save_vault_snapshots(self, game_id: str = "") -> Dict[str, Any]:
        """``list_save_vault`` 的别名（兼容按 save_vault.list_snapshots 命名的调用）。"""
        return await self.list_save_vault(game_id)

    async def delete_save_vault_snapshot(
        self, game_id: str = "", snapshot_id: str = ""
    ) -> Dict[str, Any]:
        """删除一条本地存档快照索引（只删索引，不删存档文件）。"""
        target = str(game_id or "").strip()
        snapshot = str(snapshot_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        if not snapshot:
            raise ValueError("snapshot_id is empty")
        try:
            deleted = await asyncio.to_thread(
                save_vault.delete_snapshot, self._save_vault_root(), target, snapshot
            )
        except Exception as exc:
            raise ValueError(f"删除存档快照失败：{exc}") from exc
        return {
            "game_id": target,
            "snapshot_id": snapshot,
            "deleted": bool(deleted),
            "message": "快照已删除" if deleted else "快照不存在或已删除",
        }

    def _normalize_save_vault_allowed_roots(
        self, target_root: str, allowed_roots: Any
    ) -> List[str]:
        """归一化 build_restore_plan 的允许根目录列表。"""
        raw_items: List[Any] = []
        if isinstance(allowed_roots, (str, bytes, os.PathLike)):
            raw_items = [allowed_roots]
        elif isinstance(allowed_roots, (list, tuple, set)):
            raw_items = list(allowed_roots)
        settings = getattr(self.store, "settings", None)
        if raw_items:
            candidates = list(raw_items)
        else:
            candidates = [
                target_root,
                os.path.expanduser("~"),
                str(getattr(settings, "install_dir", "") or ""),
                str(getattr(settings, "download_dir", "") or ""),
                self._feature_state_root(),
            ]
        normalized: List[str] = []
        seen: set = set()
        for raw in candidates:
            text = str(raw or "").strip()
            if not text:
                continue
            path = self._normalize_dir_path(text)
            if not path or path in seen:
                continue
            seen.add(path)
            normalized.append(path)
        return normalized

    async def build_save_vault_restore_plan(
        self,
        game_id: str = "",
        snapshot_id: str = "",
        target_root: str = "",
        allowed_roots: Any = None,
    ) -> Dict[str, Any]:
        """生成存档恢复计划（只读校验，绝不自动执行恢复）。"""
        target = str(game_id or "").strip()
        snapshot = str(snapshot_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        if not snapshot:
            raise ValueError("snapshot_id is empty")

        root = self._save_vault_root()
        try:
            info = await asyncio.to_thread(save_vault.get_snapshot, root, target, snapshot)
        except Exception as exc:
            raise ValueError(f"读取存档快照失败：{exc}") from exc
        if info is None:
            raise ValueError(f"快照不存在: {target}/{snapshot}")
        manifest = info.get("manifest") if isinstance(info.get("manifest"), Mapping) else {}
        record = self._find_installed_record(game_id=target)
        settings = getattr(self.store, "settings", None)

        resolved_target = str(target_root or "").strip()
        if not resolved_target:
            resolved_target = str(manifest.get("base") or "").strip()
        if not resolved_target and record is not None:
            resolved_target = str(record.install_path or "").strip()
        if not resolved_target:
            resolved_target = str(getattr(settings, "install_dir", "") or "").strip()
        if not resolved_target:
            raise ValueError("无法确定恢复目标目录，请传入 target_root")
        resolved_target = self._normalize_dir_path(resolved_target)
        if not resolved_target:
            raise ValueError(f"target_root 无效: {target_root!r}")

        allowed = self._normalize_save_vault_allowed_roots(resolved_target, allowed_roots)
        if not allowed:
            raise ValueError("allowed_roots 不能为空")
        try:
            plan = await asyncio.to_thread(
                save_vault.build_restore_plan,
                root,
                target,
                snapshot,
                allowed,
                resolved_target,
            )
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"生成存档恢复计划失败：{exc}") from exc
        result = dict(plan) if isinstance(plan, Mapping) else {}
        result["dry_run"] = True
        result["message"] = "恢复计划已生成；本接口只读校验，不会写入任何存档文件"
        return result

    async def export_backup(
        self,
        zip_path: str = "",
        include_cloud_index: Any = True,
        include_covers: Any = False,
    ) -> Dict[str, Any]:
        """导出本机插件状态为 zip 备份包（凭据字段会被脱敏）。"""
        state_dir = self._feature_state_root()
        try:
            os.makedirs(state_dir, exist_ok=True)
        except OSError:
            pass
        output_path = self._normalize_backup_output_path(zip_path)
        include_index = self._feature_bool(include_cloud_index, True)
        include_cover = self._feature_bool(include_covers, False)
        try:
            plan = await asyncio.to_thread(
                backup_migrate.build_export_plan,
                state_dir,
                include_cloud_index=include_index,
                include_covers=include_cover,
            )
            bundle = await asyncio.to_thread(
                backup_migrate.create_bundle, state_dir, output_path, plan
            )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"导出备份失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"导出备份失败：{exc}") from exc
        result = dict(bundle) if isinstance(bundle, Mapping) else {}
        return {
            "zip_path": str(result.get("zip_path") or output_path),
            "size_bytes": max(0, _safe_int(result.get("zip_size"), 0)),
            "total_bytes": max(0, _safe_int(result.get("total_bytes"), 0)),
            "file_count": max(0, _safe_int(result.get("file_count"), 0)),
            "created_at": max(0, _safe_int(result.get("created_at"), 0)),
            "created_at_text": str(result.get("created_at_text") or ""),
            "bundle_version": max(0, _safe_int(result.get("bundle_version"), 0)),
            "source": dict(result.get("source") or {}),
            "include_cloud_index": bool(result.get("include_cloud_index", include_index)),
            "include_covers": bool(result.get("include_covers", include_cover)),
            "warnings": list(result.get("warnings") or [])[:20],
            "redaction_count": max(0, _safe_int(result.get("redaction_count"), 0)),
            "message": "备份已导出（不含登录凭据；恢复后需要重新登录）",
        }

    async def inspect_backup(self, zip_path: str = "") -> Dict[str, Any]:
        """读取备份包清单（不执行包内内容）。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        try:
            info = await asyncio.to_thread(backup_migrate.inspect_bundle, target)
        except backup_migrate.BackupError as exc:
            raise ValueError(f"备份包不可用：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"读取备份包失败：{exc}") from exc
        result = dict(info) if isinstance(info, Mapping) else {"ok": False}
        result["message"] = "备份包读取成功"
        return result

    async def build_backup_restore_plan(
        self,
        zip_path: str = "",
        target_state_dir: str = "",
        path_map: Any = None,
        overwrite: Any = False,
    ) -> Dict[str, Any]:
        """生成备份恢复计划（只读；不自动写入）。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        if path_map is not None and not isinstance(path_map, Mapping):
            raise ValueError("path_map 必须是 {旧路径: 新路径} 对象")
        target_dir = str(target_state_dir or "").strip() or self._feature_state_root()
        try:
            plan = await asyncio.to_thread(
                backup_migrate.build_restore_plan,
                target,
                target_dir,
                path_map=dict(path_map or {}),
                overwrite=self._feature_bool(overwrite, False),
            )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"生成恢复计划失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"生成恢复计划失败：{exc}") from exc
        result = dict(plan) if isinstance(plan, Mapping) else {}
        result["message"] = "恢复计划已生成；不会自动写入，请显式执行恢复"
        return result

    async def restore_backup(
        self,
        zip_path: str = "",
        target_state_dir: str = "",
        plan: Any = None,
        dry_run: Any = True,
    ) -> Dict[str, Any]:
        """执行备份恢复；``dry_run`` 默认 True，只有显式 False 且传 plan 才写盘。"""
        target = str(zip_path or "").strip()
        if not target:
            raise ValueError("zip_path 不能为空")
        target_dir = str(target_state_dir or "").strip() or self._feature_state_root()
        execute = not self._feature_bool(dry_run, True)
        if execute and not isinstance(plan, Mapping):
            raise ValueError("执行恢复需要先调用 build_backup_restore_plan 生成恢复计划")
        live_target = bool(
            execute
            and os.path.realpath(os.path.abspath(os.path.expanduser(target_dir)))
            == os.path.realpath(self._feature_state_root())
        )
        try:
            if execute:
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    dict(plan),
                    dry_run=False,
                )
            elif isinstance(plan, Mapping):
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    dict(plan),
                    dry_run=True,
                )
            else:
                generated = await asyncio.to_thread(
                    backup_migrate.build_restore_plan, target, target_dir
                )
                result = await asyncio.to_thread(
                    backup_migrate.restore_bundle,
                    target,
                    target_dir,
                    generated,
                    dry_run=True,
                )
        except backup_migrate.BackupError as exc:
            raise ValueError(f"恢复备份失败：{exc}") from exc
        except Exception as exc:
            raise ValueError(f"恢复备份失败：{exc}") from exc
        data = dict(result) if isinstance(result, Mapping) else {}
        data["dry_run"] = not execute
        data["executed"] = bool(execute)
        data["target_state_dir"] = target_dir
        if not execute:
            data["requires_restart"] = False
            data["message"] = "dry-run：未写入任何文件"
            return data
        if live_target:
            # 恢复到当前正在使用的状态目录：重新加载内存态，避免下一次保存覆盖恢复结果。
            try:
                await asyncio.to_thread(self.store.load)
                self._invalidate_panel_cache(all_data=True)
                reload_ok = True
            except Exception as exc:
                reload_ok = False
                config.logger.warning("恢复备份后重新加载状态失败: %s", exc)
            data["requires_restart"] = True
            data["state_reloaded"] = reload_ok
            data["message"] = (
                "备份已恢复到当前状态目录（登录凭据不会恢复，需要重新登录；建议重启插件）"
            )
            return data
        data["requires_restart"] = False
        data["message"] = "备份已恢复（登录凭据不会恢复，需要重新登录）"
        return data
