"""云存档恢复域：版本列表、恢复 plan/apply 与状态机。

从 tianyi_service.TianyiService 拆出的云存档恢复域（P0 渐进拆分，阶段 2B-2）。
不反向导入 tianyi_service；跨文件协作（cloud_path_flow / cloud_save_flow）一律 self.xxx()。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import tempfile
import time
import uuid
from typing import Any, Dict, List, Sequence

import config
from emulator_saves import build_restore_targets
from service_common import (
    CLOUD_SAVE_RESTORE_CONFLICT_LIMIT,
    _is_within_dir,
    _now_wall_ts,
    _safe_int,
)
from tianyi_client import TianyiApiError, list_cloud_archives

# 云存档恢复任务阶段白名单。
CLOUD_SAVE_RESTORE_TASK_STAGES = {
    "idle",
    "listing",
    "planning",
    "ready",
    "applying",
    "completed",
    "failed",
}

# 恢复冲突处理策略：覆盖（默认）/ 跳过本地已存在 / 保留两份（云端另存同目录副本）。
CLOUD_SAVE_RESTORE_CONFLICT_POLICIES = ("overwrite", "skip", "keep_both")
# keep_both 同目录副本重名避让上限。
CLOUD_SAVE_RESTORE_KEEP_BOTH_MAX_COLLISIONS = 1000
# 恢复单文件 / 单次恢复总体积安全上限（防止异常云端归档写满磁盘）。
CLOUD_SAVE_RESTORE_MAX_FILE_BYTES = 8 * 1024 * 1024 * 1024
CLOUD_SAVE_RESTORE_MAX_TOTAL_BYTES = 32 * 1024 * 1024 * 1024
# keep_both 副本文件名最大字节数（常见 Linux 文件系统单文件名上限 255）。
CLOUD_SAVE_RESTORE_COPY_NAME_MAX_BYTES = 240


def _cloud_restore_utc_timestamp() -> str:
    """返回 keep_both 副本命名用 UTC 时间戳（YYYYMMDD_HHMMSS，测试可打桩）。"""
    return time.strftime("%Y%m%d_%H%M%S", time.gmtime())


def _normalize_cloud_restore_conflict_policy(policy: Any) -> str:
    """规范化冲突处理策略；空值默认 overwrite，未知策略直接拒绝。"""
    normalized = str(policy or "").strip().lower().replace("-", "_")
    if not normalized:
        return "overwrite"
    if normalized in {"keep_both", "keepboth", "both"}:
        return "keep_both"
    if normalized in {"overwrite", "skip"}:
        return normalized
    raise TianyiApiError(f"不支持的冲突处理策略：{policy}")


def _normalize_restore_conflict_row(item: Any) -> Dict[str, Any]:
    """把冲突明细规范化为固定字段（状态快照 / 返回共用）。"""
    row = dict(item or {}) if isinstance(item, dict) else {}
    return {
        "rel_path": str(row.get("rel_path", "") or ""),
        "local_size": max(0, _safe_int(row.get("local_size"), 0)),
        "local_mtime": max(0, _safe_int(row.get("local_mtime"), 0)),
        "cloud_size": max(0, _safe_int(row.get("cloud_size"), 0)),
        "cloud_mtime": max(0, _safe_int(row.get("cloud_mtime"), 0)),
        "local_exists": bool(row.get("local_exists", False)),
        "cloud_exists": bool(row.get("cloud_exists", False)),
    }


def _normalize_restore_conflict_rows(rows: Any) -> List[Dict[str, Any]]:
    """规范化并截断冲突明细列表（总量由调用方的 *_count 字段报告）。"""
    if not isinstance(rows, list):
        return []
    return [
        _normalize_restore_conflict_row(item)
        for item in rows
        if isinstance(item, dict)
    ][:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT]


def _sanitize_restore_copy_stamp(timestamp: Any) -> str:
    """清理副本时间戳，避免任何路径分隔符/非法字符进入文件名。"""
    stamp = re.sub(r"[^0-9A-Za-z_-]", "", str(timestamp or "").strip())[:48]
    if stamp:
        return stamp
    fallback = re.sub(r"[^0-9A-Za-z_-]", "", _cloud_restore_utc_timestamp())
    return fallback or "utc"


def _build_keep_both_restore_path(dst_file: str, timestamp: str = "") -> str:
    """生成 keep_both 副本路径：同目录 <stem>.cloud-<UTC时间戳><ext>，自动避让重名。"""
    raw_dst = str(dst_file or "").strip()
    if not raw_dst:
        raise ValueError("恢复目标路径为空")
    directory = os.path.dirname(raw_dst) or "."
    base_name = os.path.basename(raw_dst.rstrip("/\\"))
    if not base_name:
        raise ValueError("恢复目标文件名无效")
    stem, ext = os.path.splitext(base_name)
    if not stem:
        stem, ext = base_name, ""
    suffix = f".cloud-{_sanitize_restore_copy_stamp(timestamp)}"

    def _fit_name(candidate_stem: str, counter: int = 0) -> str:
        counter_suffix = f"-{counter}" if counter > 0 else ""
        tail = f"{suffix}{counter_suffix}{ext}"
        max_stem_bytes = max(1, CLOUD_SAVE_RESTORE_COPY_NAME_MAX_BYTES - len(tail.encode("utf-8")))
        encoded = candidate_stem.encode("utf-8", "replace")
        if len(encoded) <= max_stem_bytes:
            return f"{candidate_stem}{tail}"
        trimmed = encoded[:max_stem_bytes].decode("utf-8", "ignore").rstrip(" .")
        return f"{trimmed or 'save'}{tail}"

    candidate = os.path.join(directory, _fit_name(stem, 0))
    counter = 1
    while os.path.lexists(candidate):
        if counter > CLOUD_SAVE_RESTORE_KEEP_BOTH_MAX_COLLISIONS:
            raise RuntimeError("保留两份副本重名过多，已中止")
        counter += 1
        candidate = os.path.join(directory, _fit_name(stem, counter))
    return candidate


def _atomic_copy_restore_file(src_file: str, dst_file: str, *, exclusive: bool = False) -> None:
    """同目录临时文件 + fsync + os.replace，避免写入中断留下半个存档。

    ``exclusive=True`` 时先用 ``O_EXCL`` 预留目标，保证同名副本不会被静默覆盖。
    """
    dst_dir = os.path.dirname(dst_file) or "."
    os.makedirs(dst_dir, exist_ok=True)
    reserved = False
    if exclusive:
        try:
            fd = os.open(dst_file, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError as exc:
            raise FileExistsError(f"目标副本已存在：{os.path.basename(dst_file)}") from exc
        os.close(fd)
        reserved = True
    temp_path = ""
    try:
        fd, temp_path = tempfile.mkstemp(prefix=".freedeckcy-restore-", suffix=".tmp", dir=dst_dir)
        os.close(fd)
        shutil.copy2(src_file, temp_path)
        try:
            with open(temp_path, "rb") as handle:
                os.fsync(handle.fileno())
        except OSError:
            # fsync 只是持久化增强；个别文件系统不支持时不影响恢复结果。
            pass
        os.replace(temp_path, dst_file)
    except Exception:
        if temp_path:
            try:
                os.remove(temp_path)
            except OSError:
                pass
        if reserved:
            try:
                os.remove(dst_file)
            except OSError:
                pass
        raise


def _cloud_restore_allowed_roots(plan: Dict[str, Any]) -> List[str]:
    """返回恢复计划允许写入的目标根目录（用于执行期路径越界校验）。"""
    roots: List[str] = []
    target_dir = str(plan.get("target_dir", "") or "").strip()
    if target_dir:
        roots.append(target_dir)
    entry_target_dirs = plan.get("entry_target_dirs")
    if isinstance(entry_target_dirs, dict):
        for value in entry_target_dirs.values():
            text = str(value or "").strip()
            if text and text not in roots:
                roots.append(text)
    return roots


class CloudSaveRestoreFlowMixin:
    """云存档恢复编排；由 TianyiService 继承。"""

    def _new_cloud_save_restore_state(self) -> Dict[str, Any]:
        """构建云存档恢复任务默认状态。"""
        return {
            "stage": "idle",
            "message": "未开始",
            "reason": "",
            "running": False,
            "progress": 0.0,
            "target_game_id": "",
            "target_game_title": "",
            "target_game_key": "",
            "target_version": "",
            "selected_entry_ids": [],
            "selected_target_dir": "",
            "requires_confirmation": False,
            "conflict_count": 0,
            "conflict_samples": [],
            "conflicts": [],
            "restored_files": 0,
            "restored_entries": 0,
            "results": [],
            "diagnostics": {},
            "updated_at": _now_wall_ts(),
            "last_result": dict(self.store.cloud_save_restore_last_result or {}),
        }

    def _copy_cloud_save_restore_result(self, item: Dict[str, Any]) -> Dict[str, Any]:
        """复制单条恢复结果并规范字段。"""
        result = dict(item or {})
        result["entry_id"] = str(result.get("entry_id", "") or "")
        result["entry_name"] = str(result.get("entry_name", "") or "")
        result["status"] = str(result.get("status", "") or "")
        result["reason"] = str(result.get("reason", "") or "")
        result["file_count"] = max(0, _safe_int(result.get("file_count"), 0))
        diagnostics = result.get("diagnostics", {})
        result["diagnostics"] = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        return result

    def _cloud_save_restore_state_snapshot_locked(self) -> Dict[str, Any]:
        """在已持锁场景下复制恢复状态。"""
        state = dict(self._cloud_save_restore_state or {})
        selected_entry_ids = state.get("selected_entry_ids", [])
        if isinstance(selected_entry_ids, list):
            state["selected_entry_ids"] = [str(item or "") for item in selected_entry_ids if str(item or "").strip()]
        else:
            state["selected_entry_ids"] = []

        conflict_samples = state.get("conflict_samples", [])
        if isinstance(conflict_samples, list):
            state["conflict_samples"] = [str(item or "") for item in conflict_samples if str(item or "").strip()]
        else:
            state["conflict_samples"] = []

        state["conflicts"] = _normalize_restore_conflict_rows(state.get("conflicts", []))

        results = state.get("results", [])
        if isinstance(results, list):
            state["results"] = [
                self._copy_cloud_save_restore_result(item)
                for item in results
                if isinstance(item, dict)
            ]
        else:
            state["results"] = []

        diagnostics = state.get("diagnostics", {})
        state["diagnostics"] = dict(diagnostics) if isinstance(diagnostics, dict) else {}
        last_result = state.get("last_result", {})
        state["last_result"] = dict(last_result) if isinstance(last_result, dict) else {}
        return state

    async def _set_cloud_save_restore_state(self, **patch: Any) -> Dict[str, Any]:
        """更新恢复状态并返回快照。"""
        async with self._cloud_save_restore_lock:
            state = self._cloud_save_restore_state
            for key, value in patch.items():
                if key == "stage":
                    stage = str(value or "idle")
                    if stage not in CLOUD_SAVE_RESTORE_TASK_STAGES:
                        stage = "idle"
                    state["stage"] = stage
                    continue
                if key == "running":
                    state["running"] = bool(value)
                    continue
                if key == "progress":
                    try:
                        progress = float(value)
                    except Exception:
                        progress = 0.0
                    state["progress"] = max(0.0, min(100.0, round(progress, 2)))
                    continue
                if key in {"message", "reason", "target_game_id", "target_game_title", "target_game_key", "target_version", "selected_target_dir"}:
                    state[key] = str(value or "")
                    continue
                if key in {"requires_confirmation"}:
                    state[key] = bool(value)
                    continue
                if key in {"conflict_count", "restored_files", "restored_entries"}:
                    state[key] = max(0, _safe_int(value, 0))
                    continue
                if key == "selected_entry_ids":
                    rows = value if isinstance(value, list) else []
                    state["selected_entry_ids"] = [str(item or "") for item in rows if str(item or "").strip()]
                    continue
                if key == "conflict_samples":
                    rows = value if isinstance(value, list) else []
                    state["conflict_samples"] = [str(item or "") for item in rows if str(item or "").strip()]
                    continue
                if key == "conflicts":
                    state["conflicts"] = _normalize_restore_conflict_rows(value)
                    continue
                if key == "results":
                    rows = value if isinstance(value, list) else []
                    state["results"] = [
                        self._copy_cloud_save_restore_result(item)
                        for item in rows
                        if isinstance(item, dict)
                    ]
                    continue
                if key == "diagnostics":
                    state["diagnostics"] = dict(value) if isinstance(value, dict) else {}
                    continue
                if key == "last_result":
                    state["last_result"] = dict(value) if isinstance(value, dict) else {}
                    continue
                state[key] = value

            state["updated_at"] = _now_wall_ts()
            return self._cloud_save_restore_state_snapshot_locked()

    async def _get_cloud_save_restore_state_snapshot(self) -> Dict[str, Any]:
        """获取云存档恢复状态快照。"""
        async with self._cloud_save_restore_lock:
            return self._cloud_save_restore_state_snapshot_locked()

    async def _clear_cloud_save_restore_plan(self) -> None:
        """清理恢复计划临时资源。"""
        async with self._cloud_save_restore_lock:
            plan = dict(self._cloud_save_restore_plan or {})
            self._cloud_save_restore_plan = {}
        self._cleanup_cloud_save_temp_paths(list(plan.get("temp_paths") or []))

    async def get_cloud_save_restore_status(self) -> Dict[str, Any]:
        """返回云存档恢复任务状态。"""
        return {"state": await self._get_cloud_save_restore_state_snapshot()}

    async def list_cloud_save_restore_options(self) -> Dict[str, Any]:
        """列出可恢复的云存档版本（按游戏分组）。"""
        login_ok, _account, _message = await self.check_login_state()
        if not login_ok:
            raise TianyiApiError("未登录，请先登录天翼云账号")

        cookie = str(self.store.login.cookie or "").strip()
        if not cookie:
            raise TianyiApiError("缺少有效登录态，请重新登录")

        await self._set_cloud_save_restore_state(
            stage="listing",
            running=True,
            message="正在拉取云存档版本列表",
            reason="",
            progress=0.0,
            diagnostics={},
        )

        games = self._collect_cloud_restore_games()
        grouped: List[Dict[str, Any]] = []
        diagnostics: List[Dict[str, Any]] = []

        try:
            total = len(games)
            for index, game in enumerate(games, start=1):
                game_id = str(game.get("game_id", "") or "").strip()
                game_title = str(game.get("game_title", "") or "").strip() or "未命名游戏"
                game_key = str(game.get("game_key", "") or "").strip()

                item: Dict[str, Any] = {
                    "game_id": game_id,
                    "game_title": game_title,
                    "game_key": game_key,
                    "versions": [],
                    "available": False,
                    "reason": "",
                }

                try:
                    listed = await list_cloud_archives(cookie=cookie, remote_folder_parts=[game_key])
                    files = listed.get("files")
                    if not isinstance(files, list):
                        files = []
                    versions: List[Dict[str, Any]] = []
                    for file_row in files:
                        if not isinstance(file_row, dict):
                            continue
                        name = str(file_row.get("name", "") or "").strip()
                        if not name.lower().endswith(".7z"):
                            continue
                        ts = self._parse_cloud_save_version_timestamp(name)
                        versions.append(
                            {
                                "version_name": name,
                                "timestamp": ts,
                                "display_time": self._format_cloud_save_version_time(ts, name),
                                "size_bytes": max(0, _safe_int(file_row.get("size"), 0)),
                                "file_id": str(file_row.get("file_id", "") or ""),
                                "last_op_time": str(file_row.get("last_op_time", "") or ""),
                            }
                        )
                    versions.sort(
                        key=lambda row: (
                            -_safe_int(row.get("timestamp"), 0),
                            str(row.get("version_name", "") or ""),
                        )
                    )

                    item["versions"] = versions
                    item["available"] = bool(versions)
                    if not versions:
                        item["reason"] = "no_valid_versions"
                    diagnostics.append(
                        {
                            "game_key": game_key,
                            "exists": bool(listed.get("exists", False)),
                            "file_count": len(versions),
                            "trace": listed.get("trace", []),
                        }
                    )
                except TianyiApiError as exc:
                    item["available"] = False
                    item["reason"] = "list_failed"
                    diagnostics.append(
                        {
                            "game_key": game_key,
                            "error": str(exc),
                            "api_diagnostics": dict(getattr(exc, "diagnostics", {}) or {}),
                        }
                    )

                grouped.append(item)
                progress = 100.0 if total <= 0 else (float(index) / float(total)) * 100.0
                await self._set_cloud_save_restore_state(
                    stage="listing",
                    running=True,
                    message=f"正在拉取版本列表 {index}/{total}",
                    progress=progress,
                )
        finally:
            await self._set_cloud_save_restore_state(
                stage="completed",
                running=False,
                progress=100.0,
                message="云存档版本列表已更新",
                diagnostics={"games": len(grouped), "details": diagnostics},
            )

        return {
            "games": grouped,
            "updated_at": _now_wall_ts(),
        }

    async def mark_cloud_save_restore_failed(self, message: str) -> None:
        """RPC 异常兜底：把恢复状态从 running 复位为 failed。"""
        try:
            await self._set_cloud_save_restore_state(
                stage="failed",
                running=False,
                progress=100.0,
                message=str(message or "云存档恢复失败")[:500],
                reason="rpc_failed",
            )
        except Exception:
            pass

    async def list_cloud_save_restore_entries(
        self,
        *,
        game_id: str,
        game_key: str,
        game_title: str,
        version_name: str,
    ) -> Dict[str, Any]:
        """读取指定版本的可选存档项。"""
        login_ok, _account, _message = await self.check_login_state()
        if not login_ok:
            raise TianyiApiError("未登录，请先登录天翼云账号")

        cookie = str(self.store.login.cookie or "").strip()
        if not cookie:
            raise TianyiApiError("缺少有效登录态，请重新登录")

        normalized_game_id = str(game_id or "").strip()
        normalized_game_title = str(game_title or "").strip()
        normalized_game_key = str(game_key or "").strip()
        normalized_version = str(version_name or "").strip()
        if not normalized_game_key:
            normalized_game_key = self._build_cloud_save_game_key(normalized_game_id, normalized_game_title)
        if not normalized_version:
            raise TianyiApiError("缺少版本名称")

        await self._set_cloud_save_restore_state(
            stage="planning",
            running=True,
            message="正在读取存档项",
            reason="",
            progress=0.0,
            target_game_id=normalized_game_id,
            target_game_title=normalized_game_title,
            target_game_key=normalized_game_key,
            target_version=normalized_version,
            diagnostics={},
        )

        try:
            bundle = await self._download_and_extract_cloud_restore_version(
                cookie=cookie,
                game_key=normalized_game_key,
                version_name=normalized_version,
            )
        except Exception as exc:
            await self._set_cloud_save_restore_state(
                stage="failed",
                running=False,
                progress=100.0,
                message=f"读取存档项失败：{exc}",
                reason="entries_failed",
            )
            raise
        try:
            extract_dir = str(bundle.get("extract_dir", "") or "")
            entries = [dict(item) for item in list(bundle.get("entries") or []) if isinstance(item, dict)]
            entry_views: List[Dict[str, Any]] = []
            for item in entries:
                entry_id = str(item.get("entry_id", "") or "").strip()
                entry_name = str(item.get("entry_name", "") or "").strip() or entry_id
                rel_path = str(item.get("archive_rel_path", "") or "").strip().replace("\\", "/").strip("/")
                entry_root = os.path.realpath(os.path.join(extract_dir, rel_path)) if rel_path else extract_dir
                file_count = 0
                if os.path.isfile(entry_root):
                    file_count = 1
                elif os.path.isdir(entry_root):
                    for _dirpath, _dirnames, filenames in os.walk(entry_root):
                        file_count += len(filenames)
                entry_views.append(
                    {
                        "entry_id": entry_id,
                        "entry_name": entry_name,
                        "archive_rel_path": rel_path,
                        "file_count": max(0, file_count),
                    }
                )

            await self._set_cloud_save_restore_state(
                stage="ready",
                running=False,
                progress=100.0,
                message=f"已读取 {len(entry_views)} 个存档项",
                selected_entry_ids=[str(row.get("entry_id", "") or "") for row in entry_views],
                diagnostics={},
            )

            return {
                "game_id": normalized_game_id,
                "game_key": normalized_game_key,
                "game_title": normalized_game_title,
                "version_name": normalized_version,
                "entries": entry_views,
            }
        finally:
            self._cleanup_cloud_save_temp_paths([str(bundle.get("temp_dir", "") or "")])

    async def _plan_emulator_save_restore(
        self,
        *,
        bundle: Dict[str, Any],
        manifest: Dict[str, Any],
        entries: List[Dict[str, Any]],
        selected_ids: Sequence[str],
        game_id: str,
        game_key: str,
        game_title: str,
        version_name: str,
        manifest_playtime: Dict[str, Any],
    ) -> Dict[str, Any]:
        """模拟器存档恢复计划：同机恢复到原路径，跨机落到平台默认根目录。"""
        temp_dir = str(bundle.get("temp_dir", "") or "")
        extract_dir = str(bundle.get("extract_dir", "") or "")
        record = next(
            (
                item
                for item in list(self.store.installed_games or [])
                if str(item.game_id or "") == game_id
            ),
            None,
        )
        if record is None:
            self._cleanup_cloud_save_temp_paths([temp_dir])
            raise TianyiApiError("未找到该模拟器游戏的安装记录，无法恢复存档")

        roots, entry_targets = build_restore_targets(record, entries)
        if not roots:
            self._cleanup_cloud_save_temp_paths([temp_dir])
            raise TianyiApiError("未找到该平台的模拟器存档目录")
        target_dir = roots[0]
        try:
            copy_plan = self._build_restore_copy_plan(
                extract_dir=extract_dir,
                entries=entries,
                selected_entry_ids=selected_ids,
                target_dir=target_dir,
                entry_target_dirs=entry_targets,
            )
        except Exception as exc:
            self._cleanup_cloud_save_temp_paths([temp_dir])
            raise TianyiApiError(f"模拟器存档恢复计划生成失败：{exc}") from exc

        copy_pairs = list(copy_plan.get("copy_pairs") or [])
        copy_pair_meta = [dict(item) for item in list(copy_plan.get("copy_pair_meta") or []) if isinstance(item, dict)]
        plan_items = [dict(item) for item in list(copy_plan.get("plan_items") or []) if isinstance(item, dict)]
        conflict_count = max(0, _safe_int(copy_plan.get("conflict_count"), 0))
        conflict_samples = [str(item or "") for item in list(copy_plan.get("conflict_samples") or []) if str(item or "").strip()]
        conflicts = _normalize_restore_conflict_rows(copy_plan.get("conflicts"))
        requires_confirmation = conflict_count > 0
        plan_id = uuid.uuid4().hex
        async with self._cloud_save_restore_lock:
            self._cloud_save_restore_plan = {
                "plan_id": plan_id,
                "temp_paths": [temp_dir],
                "copy_pairs": copy_pairs,
                "copy_pair_meta": copy_pair_meta,
                "plan_items": plan_items,
                "requires_confirmation": requires_confirmation,
                "conflict_count": conflict_count,
                "conflict_samples": conflict_samples,
                "conflicts": conflicts,
                "target_dir": target_dir,
                "entry_target_dirs": dict(entry_targets),
                "game_id": game_id,
                "game_key": game_key,
                "game_title": game_title,
                "version_name": version_name,
                "selected_entry_ids": list(selected_ids),
                "manifest_playtime": dict(manifest_playtime or {}),
            }

        await self._set_cloud_save_restore_state(
            stage="ready",
            running=False,
            progress=100.0,
            message="模拟器存档恢复计划已生成",
            reason="",
            selected_entry_ids=list(selected_ids),
            selected_target_dir=target_dir,
            requires_confirmation=requires_confirmation,
            conflict_count=conflict_count,
            conflict_samples=conflict_samples,
            conflicts=conflicts,
            restored_files=0,
            restored_entries=0,
            diagnostics={
                "source_strategy": "emulator_saves",
                "target_candidates": roots,
                "plan_items": plan_items,
                "manifest_playtime": dict(manifest_playtime or {}),
            },
        )
        return {
            "accepted": True,
            "plan_id": plan_id,
            "message": "模拟器存档恢复计划已生成",
            "reason": "",
            "requires_confirmation": requires_confirmation,
            "conflict_count": conflict_count,
            "conflict_samples": conflict_samples,
            "conflicts": conflicts,
            "target_candidates": roots,
            "selected_target_dir": target_dir,
            "selected_entry_ids": list(selected_ids),
            "available_entries": entries,
            "restorable_files": len(copy_pairs),
            "restorable_entries": len(plan_items),
        }

    async def plan_cloud_save_restore(
        self,
        *,
        game_id: str,
        game_key: str,
        game_title: str,
        version_name: str,
        selected_entry_ids: Sequence[str],
        target_dir: str = "",
    ) -> Dict[str, Any]:
        """生成恢复计划（冲突探测，不写入）。"""
        login_ok, _account, _message = await self.check_login_state()
        if not login_ok:
            raise TianyiApiError("未登录，请先登录天翼云账号")

        cookie = str(self.store.login.cookie or "").strip()
        if not cookie:
            raise TianyiApiError("缺少有效登录态，请重新登录")

        normalized_game_id = str(game_id or "").strip()
        normalized_game_title = str(game_title or "").strip() or "未命名游戏"
        normalized_game_key = str(game_key or "").strip()
        normalized_version = str(version_name or "").strip()
        if not normalized_game_key:
            normalized_game_key = self._build_cloud_save_game_key(normalized_game_id, normalized_game_title)
        if not normalized_version:
            raise TianyiApiError("缺少版本名称")

        await self._clear_cloud_save_restore_plan()
        await self._set_cloud_save_restore_state(
            stage="planning",
            running=True,
            progress=0.0,
            message="正在生成恢复计划",
            reason="",
            target_game_id=normalized_game_id,
            target_game_title=normalized_game_title,
            target_game_key=normalized_game_key,
            target_version=normalized_version,
            selected_target_dir="",
            selected_entry_ids=[],
            requires_confirmation=False,
            conflict_count=0,
            conflict_samples=[],
            conflicts=[],
            restored_files=0,
            restored_entries=0,
            results=[],
            diagnostics={},
        )

        try:
            bundle = await self._download_and_extract_cloud_restore_version(
                cookie=cookie,
                game_key=normalized_game_key,
                version_name=normalized_version,
            )
        except Exception as exc:
            await self._set_cloud_save_restore_state(
                stage="failed",
                running=False,
                progress=100.0,
                message=f"生成恢复计划失败：{exc}",
                reason="plan_failed",
            )
            raise

        temp_dir = str(bundle.get("temp_dir", "") or "")
        extract_dir = str(bundle.get("extract_dir", "") or "")
        manifest = dict(bundle.get("manifest") or {})
        manifest_playtime = self._extract_manifest_playtime_payload(manifest)
        entries = [dict(item) for item in list(bundle.get("entries") or []) if isinstance(item, dict)]
        available_entry_ids = [str(item.get("entry_id", "") or "").strip() for item in entries if str(item.get("entry_id", "") or "").strip()]
        selected_ids = [str(item or "").strip() for item in list(selected_entry_ids or []) if str(item or "").strip()]
        if not selected_ids:
            selected_ids = list(available_entry_ids)

        if str(manifest.get("source_strategy", "") or "").strip() == "emulator_saves":
            try:
                return await self._plan_emulator_save_restore(
                    bundle=bundle,
                    manifest=manifest,
                    entries=entries,
                    selected_ids=selected_ids,
                    game_id=normalized_game_id,
                    game_key=normalized_game_key,
                    game_title=normalized_game_title,
                    version_name=normalized_version,
                    manifest_playtime=manifest_playtime,
                )
            except Exception as exc:
                await self._set_cloud_save_restore_state(
                    stage="failed",
                    running=False,
                    progress=100.0,
                    message=f"模拟器存档恢复计划失败：{exc}",
                    reason="plan_failed",
                )
                raise

        entry_target_dirs: Dict[str, str] = {}
        compat_user_dir = self._resolve_current_compat_user_dir(normalized_game_id)
        selected_set = {str(item or "").strip() for item in list(selected_ids or []) if str(item or "").strip()}
        if compat_user_dir and selected_set:
            for entry in entries:
                entry_id = str(entry.get("entry_id", "") or "").strip()
                if not entry_id or entry_id not in selected_set:
                    continue
                source_path = str(entry.get("source_path", "") or "").strip()
                archive_rel_path = str(entry.get("archive_rel_path", "") or "").strip().replace("\\", "/").strip("/")
                relative = self._extract_proton_relative_path(
                    source_path=source_path,
                    archive_rel_path=archive_rel_path,
                )
                if not relative:
                    continue
                candidate = os.path.join(compat_user_dir, *[part for part in relative.split("/") if part])
                normalized_candidate = self._normalize_dir_path(candidate)
                if normalized_candidate:
                    entry_target_dirs[entry_id] = normalized_candidate

        auto_target_ready = bool(selected_set) and len(entry_target_dirs) >= len(selected_set)
        target_candidates: List[str] = []
        diagnostics: Dict[str, Any] = {
            "compat_user_dir": compat_user_dir,
            "auto_target_from_manifest": auto_target_ready,
            "entry_target_dirs": dict(entry_target_dirs),
        }

        normalized_target = self._normalize_dir_path(str(target_dir or "").strip())
        if auto_target_ready:
            if normalized_target and normalized_target not in set(entry_target_dirs.values()):
                diagnostics["requested_target_dir"] = normalized_target
                diagnostics["target_dir_stale"] = True
            normalized_target = compat_user_dir or self._normalize_dir_path(next(iter(entry_target_dirs.values()), ""))
        else:
            target_result = self._resolve_cloud_restore_target_candidates(
                game_id=normalized_game_id,
                game_key=normalized_game_key,
                game_title=normalized_game_title,
                entries=entries,
            )
            target_candidates = [str(item or "") for item in list(target_result.get("candidates") or []) if str(item or "").strip()]
            diagnostics = {
                **diagnostics,
                **dict(target_result.get("diagnostics") or {}),
            }

            if not target_candidates:
                self._cleanup_cloud_save_temp_paths([temp_dir])
                await self._set_cloud_save_restore_state(
                    stage="failed",
                    running=False,
                    progress=100.0,
                    message="未找到可恢复的目标目录",
                    reason="target_not_found",
                    selected_entry_ids=selected_ids,
                    diagnostics=diagnostics,
                )
                return {
                    "accepted": False,
                    "reason": "target_not_found",
                    "message": "未找到可恢复的目标目录，请确保游戏已安装并至少启动过一次",
                    "requires_confirmation": False,
                    "conflict_count": 0,
                    "conflict_samples": [],
                    "conflicts": [],
                    "target_candidates": [],
                    "available_entries": entries,
                }

            if normalized_target and normalized_target not in target_candidates:
                diagnostics["requested_target_dir"] = normalized_target
                diagnostics["target_dir_stale"] = True
                normalized_target = ""

            if not normalized_target:
                if len(target_candidates) == 1:
                    normalized_target = target_candidates[0]
                else:
                    self._cleanup_cloud_save_temp_paths([temp_dir])
                    await self._set_cloud_save_restore_state(
                        stage="ready",
                        running=False,
                        progress=100.0,
                        message="检测到多个目标目录，请先选择",
                        reason="target_selection_required",
                        selected_entry_ids=selected_ids,
                        diagnostics=diagnostics,
                    )
                    return {
                        "accepted": False,
                        "reason": "target_selection_required",
                        "message": "检测到多个目标目录，请先选择恢复目标",
                        "requires_confirmation": False,
                        "conflict_count": 0,
                        "conflict_samples": [],
                        "conflicts": [],
                        "target_candidates": target_candidates,
                        "available_entries": entries,
                    }

        copy_plan = self._build_restore_copy_plan(
            extract_dir=extract_dir,
            entries=entries,
            selected_entry_ids=selected_ids,
            target_dir=normalized_target,
            entry_target_dirs=entry_target_dirs,
        )
        copy_pairs = list(copy_plan.get("copy_pairs") or [])
        copy_pair_meta = [dict(item) for item in list(copy_plan.get("copy_pair_meta") or []) if isinstance(item, dict)]
        plan_items = [dict(item) for item in list(copy_plan.get("plan_items") or []) if isinstance(item, dict)]
        conflict_count = max(0, _safe_int(copy_plan.get("conflict_count"), 0))
        conflict_samples = [str(item or "") for item in list(copy_plan.get("conflict_samples") or []) if str(item or "").strip()]
        conflicts = _normalize_restore_conflict_rows(copy_plan.get("conflicts"))
        requires_confirmation = conflict_count > 0

        plan_id = uuid.uuid4().hex
        async with self._cloud_save_restore_lock:
            self._cloud_save_restore_plan = {
                "plan_id": plan_id,
                "temp_paths": [temp_dir],
                "copy_pairs": copy_pairs,
                "copy_pair_meta": copy_pair_meta,
                "plan_items": plan_items,
                "requires_confirmation": requires_confirmation,
                "conflict_count": conflict_count,
                "conflict_samples": conflict_samples,
                "conflicts": conflicts,
                "target_dir": normalized_target,
                "entry_target_dirs": dict(entry_target_dirs),
                "game_id": normalized_game_id,
                "game_key": normalized_game_key,
                "game_title": normalized_game_title,
                "version_name": normalized_version,
                "selected_entry_ids": selected_ids,
                "manifest_playtime": manifest_playtime,
            }

        await self._set_cloud_save_restore_state(
            stage="ready",
            running=False,
            progress=100.0,
            message="恢复计划已生成",
            reason="",
            selected_entry_ids=selected_ids,
            selected_target_dir=normalized_target,
            requires_confirmation=requires_confirmation,
            conflict_count=conflict_count,
            conflict_samples=conflict_samples,
            conflicts=conflicts,
            restored_files=0,
            restored_entries=0,
            diagnostics={
                **diagnostics,
                "target_candidates": target_candidates,
                "plan_items": plan_items,
                "manifest_playtime": manifest_playtime,
            },
        )

        return {
            "accepted": True,
            "plan_id": plan_id,
            "message": "恢复计划已生成",
            "reason": "",
            "requires_confirmation": requires_confirmation,
            "conflict_count": conflict_count,
            "conflict_samples": conflict_samples,
            "conflicts": conflicts,
            "target_candidates": target_candidates,
            "selected_target_dir": normalized_target,
            "selected_entry_ids": selected_ids,
            "available_entries": entries,
            "restorable_files": len(copy_pairs),
            "restorable_entries": len(plan_items),
        }

    async def apply_cloud_save_restore(
        self,
        *,
        plan_id: str,
        confirm_overwrite: bool = False,
        conflict_policy: str = "overwrite",
    ) -> Dict[str, Any]:
        """执行恢复计划（按冲突策略确认后写入）。"""
        normalized_plan_id = str(plan_id or "").strip()
        if not normalized_plan_id:
            raise TianyiApiError("缺少 plan_id")
        normalized_policy = _normalize_cloud_restore_conflict_policy(conflict_policy)

        async with self._cloud_save_restore_lock:
            plan = dict(self._cloud_save_restore_plan or {})

        if not plan or str(plan.get("plan_id", "") or "").strip() != normalized_plan_id:
            raise TianyiApiError("恢复计划不存在或已过期，请重新规划")

        requires_confirmation = bool(plan.get("requires_confirmation", False))
        # 只有默认覆盖策略需要显式确认；skip / keep_both 不覆盖本地文件，可直接执行。
        needs_overwrite_confirmation = requires_confirmation and normalized_policy == "overwrite"
        if needs_overwrite_confirmation and not bool(confirm_overwrite):
            result_payload = {
                "status": "cancelled",
                "reason": "user_cancelled",
                "message": "用户已取消覆盖恢复",
                "conflict_policy": normalized_policy,
                "game_id": str(plan.get("game_id", "") or ""),
                "game_key": str(plan.get("game_key", "") or ""),
                "game_title": str(plan.get("game_title", "") or ""),
                "version_name": str(plan.get("version_name", "") or ""),
                "target_dir": str(plan.get("target_dir", "") or ""),
                "selected_entry_ids": list(plan.get("selected_entry_ids") or []),
                "restored_files": 0,
                "restored_entries": 0,
                "conflicts_overwritten": 0,
                "backed_up_files": 0,
                "backup_suffix": "",
                "backup_dir": "",
                "skipped_conflicts": [],
                "skipped_conflicts_count": 0,
                "kept_both": [],
                "kept_both_count": 0,
                "results": [],
                "diagnostics": {
                    "requires_confirmation": True,
                    "conflict_policy": normalized_policy,
                },
                "finished_at": _now_wall_ts(),
            }
            await asyncio.to_thread(self.store.set_cloud_save_restore_last_result, result_payload)
            await self._set_cloud_save_restore_state(
                stage="failed",
                running=False,
                progress=100.0,
                message=result_payload["message"],
                reason=result_payload["reason"],
                restored_files=0,
                restored_entries=0,
                results=[],
                conflicts=[],
                diagnostics=dict(result_payload.get("diagnostics", {}) or {}),
                last_result=result_payload,
            )
            await self._clear_cloud_save_restore_plan()
            return result_payload

        copy_pairs = list(plan.get("copy_pairs") or [])
        copy_pair_meta = [dict(item) for item in list(plan.get("copy_pair_meta") or []) if isinstance(item, dict)]
        plan_items = [dict(item) for item in list(plan.get("plan_items") or []) if isinstance(item, dict)]
        target_dir = str(plan.get("target_dir", "") or "")
        allowed_roots = _cloud_restore_allowed_roots(plan)
        restored_files = 0
        backed_up_files = 0
        overwritten_conflicts = 0
        skipped_rows: List[Dict[str, Any]] = []
        skipped_total = 0
        kept_both_rows: List[Dict[str, Any]] = []
        kept_both_total = 0
        entry_stats: Dict[str, Dict[str, int]] = {}
        copied_bytes = 0
        keep_both_stamp = _cloud_restore_utc_timestamp()
        backup_suffix = f"cloud-save-{time.strftime('%Y%m%d_%H%M%S')}-{uuid.uuid4().hex[:6]}"
        backup_root = os.path.join(str(config.DECKY_SEND_DIR), "backups", backup_suffix)
        results: List[Dict[str, Any]] = []
        exception_text = ""

        def _entry_bucket(entry_id: str) -> Dict[str, int]:
            key = str(entry_id or "")
            return entry_stats.setdefault(key, {"restored": 0, "skipped": 0, "kept_both": 0})

        await self._set_cloud_save_restore_state(
            stage="applying",
            running=True,
            progress=0.0,
            message="正在恢复存档",
            reason="",
            restored_files=0,
            restored_entries=0,
            results=[],
            conflicts=[],
        )

        try:
            total_files = len(copy_pairs)
            failed_files = 0
            for index, (src, dst) in enumerate(copy_pairs, start=1):
                raw_src = str(src or "").strip()
                raw_dst = str(dst or "").strip()
                dst_file = os.path.realpath(os.path.expanduser(raw_dst)) if raw_dst else ""
                src_file = os.path.realpath(os.path.expanduser(raw_src)) if raw_src else ""
                pair_meta = copy_pair_meta[index - 1] if index - 1 < len(copy_pair_meta) else {}
                rel_path = str(pair_meta.get("rel_path", "") or "").strip()
                if not rel_path:
                    rel_path = self._format_restore_rel_path(dst_file, *allowed_roots)
                entry_id = str(pair_meta.get("entry_id", "") or "")
                if not dst_file:
                    failed_files += 1
                    continue
                # 执行期再次校验目标路径：只允许写回计划声明的目标根目录内。
                if allowed_roots and not any(_is_within_dir(dst_file, root) for root in allowed_roots):
                    raise RuntimeError(f"恢复目标路径越界：{rel_path or os.path.basename(dst_file)}")
                if not src_file or not os.path.isfile(src_file):
                    failed_files += 1
                    continue
                local_exists = os.path.exists(dst_file)
                # 只有真正要写文件时才做大小限制：skip 策略下跳过的冲突不读取/不复制。
                will_copy = normalized_policy == "overwrite" or not local_exists or normalized_policy == "keep_both"
                src_size = 0
                if will_copy:
                    try:
                        src_size = max(0, int(os.path.getsize(src_file)))
                    except OSError as exc:
                        raise RuntimeError(
                            f"读取存档源文件大小失败：{rel_path or os.path.basename(src_file)}"
                        ) from exc
                    if src_size > CLOUD_SAVE_RESTORE_MAX_FILE_BYTES:
                        raise RuntimeError(
                            f"存档文件超过单文件大小上限：{rel_path or os.path.basename(src_file)}"
                        )
                    if copied_bytes + src_size > CLOUD_SAVE_RESTORE_MAX_TOTAL_BYTES:
                        raise RuntimeError("本次恢复总体积超过上限，已中止")

                if normalized_policy == "skip" and local_exists:
                    # 跳过已有文件：不写盘、不备份、不改动本地内容。
                    detail = self._build_restore_conflict_detail(
                        src_file=src_file,
                        dst_file=dst_file,
                        rel_path=rel_path,
                    )
                    skipped_total += 1
                    if len(skipped_rows) < CLOUD_SAVE_RESTORE_CONFLICT_LIMIT:
                        skipped_rows.append(detail)
                    _entry_bucket(entry_id)["skipped"] += 1
                elif normalized_policy == "keep_both" and local_exists:
                    # 保留两份：本地原样保留，云端文件写到同目录 <stem>.cloud-<UTC时间戳><ext>。
                    copy_path = ""
                    for _attempt in range(8):
                        candidate = _build_keep_both_restore_path(dst_file, keep_both_stamp)
                        if os.path.dirname(candidate) != os.path.dirname(dst_file) or (
                            allowed_roots
                            and not any(_is_within_dir(candidate, root) for root in allowed_roots)
                        ):
                            raise RuntimeError(f"保留两份副本路径越界：{rel_path or os.path.basename(dst_file)}")
                        try:
                            _atomic_copy_restore_file(src_file, candidate, exclusive=True)
                        except FileExistsError:
                            # 并发/残留导致重名：重新生成下一序号，绝不覆盖已有副本。
                            continue
                        copy_path = candidate
                        break
                    if not copy_path:
                        raise RuntimeError(
                            f"保留两份副本重名冲突过多：{rel_path or os.path.basename(dst_file)}"
                        )
                    detail = self._build_restore_conflict_detail(
                        src_file=src_file,
                        dst_file=dst_file,
                        rel_path=rel_path,
                    )
                    copy_name = os.path.basename(copy_path)
                    rel_dir = rel_path.rsplit("/", 1)[0] if "/" in rel_path else ""
                    detail["copy_rel_path"] = f"{rel_dir}/{copy_name}" if rel_dir else copy_name
                    detail["copy_path"] = copy_path
                    kept_both_total += 1
                    if len(kept_both_rows) < CLOUD_SAVE_RESTORE_CONFLICT_LIMIT:
                        kept_both_rows.append(detail)
                    _entry_bucket(entry_id)["kept_both"] += 1
                    copied_bytes += src_size
                else:
                    # 覆盖策略：先备份被覆盖文件到独立目录（不放在存档树里，避免被下次云上传打包）。
                    if normalized_policy == "overwrite" and (os.path.isdir(dst_file) or local_exists):
                        try:
                            os.makedirs(backup_root, exist_ok=True)
                            digest = hashlib.sha1(dst_file.encode("utf-8", "replace")).hexdigest()[:12]
                            backup_path = os.path.join(
                                backup_root,
                                f"{digest}_{os.path.basename(dst_file.rstrip('/\\'))}",
                            )
                            if os.path.exists(backup_path):
                                if os.path.isdir(backup_path):
                                    shutil.rmtree(backup_path, ignore_errors=True)
                                else:
                                    os.remove(backup_path)
                            # 存档可能在 SD 卡，备份目录在 HOME：move 支持跨文件系统。
                            shutil.move(dst_file, backup_path)
                            backed_up_files += 1
                            overwritten_conflicts += 1
                        except Exception as exc:
                            raise RuntimeError(f"备份原存档失败：{exc}") from exc
                    _atomic_copy_restore_file(src_file, dst_file)
                    restored_files += 1
                    copied_bytes += src_size
                    _entry_bucket(entry_id)["restored"] += 1

                progress = 100.0 if total_files <= 0 else (float(index) / float(total_files)) * 100.0
                await self._set_cloud_save_restore_state(
                    stage="applying",
                    running=True,
                    progress=progress,
                    message=f"正在恢复文件 {index}/{total_files}",
                    restored_files=restored_files,
                )

            if failed_files > 0:
                raise RuntimeError(
                    f"存档源文件缺失/不可读 {failed_files}/{total_files}，已恢复 {restored_files} 个，未上报成功"
                )

            per_entry_mode = bool(copy_pair_meta)
            for item in plan_items:
                entry_id = str(item.get("entry_id", "") or "")
                counters = entry_stats.get(entry_id)
                if counters is None:
                    counters = (
                        {"restored": restored_files, "skipped": skipped_total, "kept_both": kept_both_total}
                        if not per_entry_mode
                        else {"restored": 0, "skipped": 0, "kept_both": 0}
                    )
                if counters["restored"] > 0:
                    entry_status = "restored"
                elif counters["kept_both"] > 0:
                    entry_status = "kept_both"
                elif counters["skipped"] > 0:
                    entry_status = "skipped"
                else:
                    entry_status = "restored"
                results.append(
                    {
                        "entry_id": entry_id,
                        "entry_name": str(item.get("entry_name", "") or ""),
                        "status": entry_status,
                        "reason": "",
                        "file_count": max(0, _safe_int(item.get("file_count"), 0)),
                        "restored_files": max(0, _safe_int(counters.get("restored"), 0)),
                        "skipped_conflicts_count": max(0, _safe_int(counters.get("skipped"), 0)),
                        "kept_both_count": max(0, _safe_int(counters.get("kept_both"), 0)),
                        "diagnostics": {},
                    }
                )
            if per_entry_mode:
                restored_entries = sum(1 for counters in entry_stats.values() if counters.get("restored", 0) > 0)
            else:
                restored_entries = len(plan_items) if restored_files > 0 else 0

            if backed_up_files:
                self._prune_cloud_save_backups()
            manifest_playtime = dict(plan.get("manifest_playtime") or {})
            playtime_merge: Dict[str, Any] = {}
            try:
                playtime_merge = await self._merge_cloud_restore_playtime(
                    game_id=str(plan.get("game_id", "") or ""),
                    game_key=str(plan.get("game_key", "") or ""),
                    target_dir=target_dir,
                    manifest_playtime=manifest_playtime,
                )
            except Exception as exc:
                playtime_merge = {
                    "merged": False,
                    "reason": "playtime_merge_failed",
                    "message": f"游玩时长合并失败：{exc}",
                }

            result_payload = {
                "status": "success",
                "reason": "",
                "message": (
                    f"云存档恢复完成（恢复文件 {restored_files}，跳过 {skipped_total}，保留两份 {kept_both_total}）"
                    + (f"，覆盖前已备份 {backed_up_files} 个同名路径" if backed_up_files else "")
                ),
                "conflict_policy": normalized_policy,
                "game_id": str(plan.get("game_id", "") or ""),
                "game_key": str(plan.get("game_key", "") or ""),
                "game_title": str(plan.get("game_title", "") or ""),
                "version_name": str(plan.get("version_name", "") or ""),
                "target_dir": target_dir,
                "selected_entry_ids": list(plan.get("selected_entry_ids") or []),
                "restored_files": restored_files,
                "backed_up_files": backed_up_files,
                "backup_suffix": backup_suffix if backed_up_files else "",
                "backup_dir": backup_root if backed_up_files else "",
                "restored_entries": restored_entries,
                "conflicts_overwritten": overwritten_conflicts if normalized_policy == "overwrite" else 0,
                "skipped_conflicts": skipped_rows[:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT],
                "skipped_conflicts_count": skipped_total,
                "kept_both": kept_both_rows[:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT],
                "kept_both_count": kept_both_total,
                "results": results,
                "diagnostics": {
                    "requires_confirmation": requires_confirmation,
                    "conflict_policy": normalized_policy,
                    "backup_suffix": backup_suffix,
                    "backup_dir": backup_root if backed_up_files else "",
                    "backed_up_files": backed_up_files,
                    "skipped_conflicts_count": skipped_total,
                    "kept_both_count": kept_both_total,
                    "conflict_samples": list(plan.get("conflict_samples") or []),
                    "entry_target_dirs": dict(plan.get("entry_target_dirs") or {}),
                    "playtime_merge": playtime_merge,
                },
                "finished_at": _now_wall_ts(),
            }
            await asyncio.to_thread(self.store.set_cloud_save_restore_last_result, result_payload)
            await self._set_cloud_save_restore_state(
                stage="completed",
                running=False,
                progress=100.0,
                message=str(result_payload.get("message", "") or "恢复完成"),
                reason="",
                restored_files=restored_files,
                restored_entries=restored_entries,
                results=results,
                diagnostics=dict(result_payload.get("diagnostics", {}) or {}),
                last_result=result_payload,
            )
            return result_payload
        except Exception as exc:
            exception_text = str(exc)
            result_payload = {
                "status": "failed",
                "reason": "apply_failed",
                "message": f"云存档恢复失败：{exc}",
                "conflict_policy": normalized_policy,
                "game_id": str(plan.get("game_id", "") or ""),
                "game_key": str(plan.get("game_key", "") or ""),
                "game_title": str(plan.get("game_title", "") or ""),
                "version_name": str(plan.get("version_name", "") or ""),
                "target_dir": target_dir,
                "selected_entry_ids": list(plan.get("selected_entry_ids") or []),
                "restored_files": restored_files,
                "backed_up_files": backed_up_files,
                "backup_suffix": backup_suffix if backed_up_files else "",
                "backup_dir": backup_root if backed_up_files else "",
                "restored_entries": 0,
                "conflicts_overwritten": overwritten_conflicts if normalized_policy == "overwrite" else 0,
                "skipped_conflicts": skipped_rows[:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT],
                "skipped_conflicts_count": skipped_total,
                "kept_both": kept_both_rows[:CLOUD_SAVE_RESTORE_CONFLICT_LIMIT],
                "kept_both_count": kept_both_total,
                "results": results,
                "diagnostics": {
                    "exception": exception_text,
                    "conflict_policy": normalized_policy,
                    "skipped_conflicts_count": skipped_total,
                    "kept_both_count": kept_both_total,
                },
                "finished_at": _now_wall_ts(),
            }
            await asyncio.to_thread(self.store.set_cloud_save_restore_last_result, result_payload)
            await self._set_cloud_save_restore_state(
                stage="failed",
                running=False,
                progress=100.0,
                message=str(result_payload.get("message", "") or "恢复失败"),
                reason=str(result_payload.get("reason", "") or "apply_failed"),
                restored_files=restored_files,
                restored_entries=0,
                results=results,
                diagnostics=dict(result_payload.get("diagnostics", {}) or {}),
                last_result=result_payload,
            )
            return result_payload
        finally:
            await self._clear_cloud_save_restore_plan()
