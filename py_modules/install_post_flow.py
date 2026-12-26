"""安装收尾（下载完成 → 解压 → 注册 Steam/模拟器）编排。

从 tianyi_service.TianyiService 拆出的安装域后半（P0 渐进拆分，阶段 2A-2）：
- 安装目录锁与安装根目录解析；
- 下载收尾主流程（按安装目录串行、分卷/多包合并、归档校验失败重下）；
- staging 解压/合并与可执行文件定位；
- Steam 快捷方式与模拟器注册（含 3DS CIA 自动安装）。

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
跨文件协作（install_flow）一律 self.xxx()，不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

import config
from archive_bundle import build_bundle_index, looks_like_multi_volume_name
from baidu_client import delete_baidu_home_file
from baidu_openapi_client import delete_baidu_openapi_transfer_file
from emulator_manager import (
    create_launch_wrapper,
    emulator_name_for_platform,
    ensure_emulator,
    find_rom_file,
    get_spec,
)
from emulator_setup import setup_emulator
from quark_client import cleanup_quark_transfer
from service_common import (
    ArchiveRepairScheduled,
    InstallRetryable,
    _disk_free_bytes,
    _format_size_bytes,
    _is_within_dir,
    _now_wall_ts,
    _redact_text,
    _safe_int,
)
from seven_zip_manager import SevenZipError
from steam_shortcuts import add_or_update_tianyi_shortcut
from tianyi_store import TianyiInstalledGame, TianyiTaskRecord, catalog_entry_signature

# 解压前的最低剩余空间系数：压缩包之外还要留一点余量。
EXTRACT_FREE_SPACE_MARGIN = 1.05

ARCHIVE_SUFFIXES = {
    ".zip", ".tar", ".tgz", ".tar.gz", ".tbz", ".tbz2",
    ".tar.bz2", ".txz", ".tar.xz", ".7z", ".rar",
}


class InstallPostFlowMixin:
    """安装收尾编排；由 TianyiService 继承。"""

    def _install_lock_for(self, target_dir: str) -> asyncio.Lock:
        """获取某个安装目录的互斥锁（分卷/多包游戏会共用同一目标目录）。"""
        key = os.path.realpath(os.path.expanduser(str(target_dir or "")))
        lock = self._install_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._install_locks[key] = lock
        return lock

    def _resolve_install_root(self) -> str:
        """解析安装根目录并确保存在。"""
        settings = self.store.settings
        install_root = str(settings.install_dir or "").strip() or str(settings.download_dir or "").strip()
        if not install_root:
            install_root = str(
                getattr(self.plugin, "downloads_dir", config.DOWNLOADS_DIR) or config.DOWNLOADS_DIR
            )
        install_root = os.path.realpath(os.path.expanduser(install_root))
        os.makedirs(install_root, exist_ok=True)
        return install_root

    async def _post_process_completed_task(self, task: TianyiTaskRecord) -> None:
        """下载完成后执行安装与清理。

        - 同一安装目录串行：分卷/多包的多个文件不会并发解压互相覆盖；
        - 同一安装计划（group）一次性处理：全部文件都下完才进来，装完只注册一次 Steam；
        - 多分卷归档（.7z.001 / .part1.rar / .z01+zip ...）只解主卷，其余标记为 bundled。
        """
        install_root = self._resolve_install_root()
        target_dir = self._resolve_install_target_dir(task, install_root)
        os.makedirs(target_dir, exist_ok=True)

        lock = self._install_lock_for(target_dir)
        async with lock:
            all_members = self._install_group_members(task)
            members = [item for item in all_members if not item.post_processed]
            if not members:
                return

            member_paths = [self._task_local_path(member) for member in members if self._task_local_path(member)]
            bundle_index = build_bundle_index(member_paths)
            bundle_errors: Dict[str, str] = {}
            for path, (archive_set, _is_entry) in bundle_index.items():
                if archive_set.missing_parts:
                    missing_text = "、".join(archive_set.missing_parts[:3])
                    bundle_errors[path] = f"分卷不完整，缺少: {missing_text}"

            cancelled = False
            # finished=True 只在整个安装收尾（含 Steam 注册/记录写入）走完时置位；
            # 中途抛异常时保持 False，让未完成的成员留到退避重试，而不是被误标已处理。
            finished = False
            repaired_members: set[str] = set()
            try:
                failed = 0
                for member in members:
                    member_path = self._task_local_path(member)
                    bundle_entry = bundle_index.get(member_path)

                    if member_path in bundle_errors:
                        ok, message = False, bundle_errors[member_path]
                    elif bundle_entry is not None and not bundle_entry[1]:
                        # 非主卷：由主卷统一解压，避免把 .002 当成独立压缩包。
                        member.install_status = "bundled"
                        member.install_message = "分卷文件，由主卷统一解压"
                        member.updated_at = _now_wall_ts()
                        continue
                    else:
                        try:
                            ok, message = await self._install_payload(
                                member, target_dir, bundle_index=bundle_index
                            )
                        except ArchiveRepairScheduled as exc:
                            # 归档校验失败后已安排重新下载：不标记失败/已处理，
                            # 等重下完成会重新进入安装流程。
                            member.install_status = "waiting"
                            member.install_message = str(exc)
                            member.updated_at = _now_wall_ts()
                            repaired_members.add(member.task_id)
                            continue

                    member.install_status = "installed" if ok else "failed"
                    member.install_message = "安装完成" if ok else message
                    member.updated_at = _now_wall_ts()
                    if not ok:
                        failed += 1
                        config.logger.warning(
                            "Install member failed task=%s file=%s: %s",
                            member.task_id,
                            member.file_name,
                            _redact_text(str(message or ""))[:300],
                        )

                lead = self._group_install_lead(all_members or members)
                if failed == 0 and not repaired_members:
                    # 用整组（含此前已装好的分卷）计算体积/写记录，避免部分修复后体积只剩一个包
                    await self._finalize_group_install(lead=lead, members=all_members, target_dir=target_dir)
                    await self._cleanup_baidu_transfer_files(all_members)
                    await self._cleanup_quark_transfer_files(all_members)
                elif repaired_members:
                    title = str(lead.game_title or lead.file_name or "游戏")
                    lead.install_message = "归档校验失败，正在重新下载，完成后会自动安装"
                    for member in members:
                        if member.task_id in repaired_members:
                            continue
                        member.install_message = f"「{title}」有文件正在重新下载，已暂停 Steam 注册"
                else:
                    title = str(lead.game_title or lead.file_name or "游戏")
                    # 安装失败也尽力清理网盘临时转存文件，避免 /FreedeckTmp 长期残留；
                    # 本地已下载文件仍保留，手动重试安装无需重新转存。
                    await self._cleanup_baidu_transfer_files(all_members)
                    await self._cleanup_quark_transfer_files(all_members)
                    if len(members) == 1:
                        # 单文件场景保留具体失败原因（文件不存在/空间不足/解压失败）。
                        lead.install_message = lead.install_message or "安装失败"
                    else:
                        reasons = "；".join(
                            str(member.install_message or "")
                            for member in members
                            if member.install_status == "failed" and member.install_message
                        )
                        lead.install_message = (
                            f"安装失败（{failed}/{len(members)} 个文件包出错），未注册到 Steam"
                            + (f"：{reasons}" if reasons else "")
                        )
                        for member in members:
                            if member.install_status == "failed":
                                continue
                            member.install_message = f"「{title}」有文件安装失败，已跳过 Steam 注册"
                finished = True
                config.logger.info(
                    "Post-process finished task=%s status=%s message=%s",
                    lead.task_id,
                    lead.install_status,
                    _redact_text(str(lead.install_message or ""))[:300],
                )
            except asyncio.CancelledError:
                # 插件卸载/取消时不要把任务标记成已完成，重启后还能继续。
                cancelled = True
                raise
            finally:
                if not cancelled:
                    # 标记放在工作结束之后：解压中崩溃时任务仍未处理，下次启动会被重新拾起。
                    # 只有整组收尾真正完成才标记 post_processed；异常中断时保持未处理，
                    # 由 _run_post_process_task 的退避重试继续推进，避免“提示会自动重试但永不再试”。
                    for member in members:
                        if finished and member.task_id not in repaired_members:
                            member.post_processed = True
                        else:
                            member.post_processed = False
                            if not finished and str(member.install_status or "") in {"installing", "waiting"}:
                                member.install_status = "failed"
                                member.install_message = "安装流程异常中断，稍后自动重试"
                        member.updated_at = _now_wall_ts()
                    self._invalidate_panel_cache(tasks=True)

    async def _cleanup_baidu_transfer_files(self, members: Sequence[TianyiTaskRecord]) -> None:
        """安装结束后清理百度网盘转存目录，避免占满用户网盘。"""
        for member in members:
            provider = str(member.provider or "")
            if provider not in {"baidu", "baidu_openapi"}:
                continue
            share_ctx = member.share_ctx if isinstance(member.share_ctx, dict) else {}
            if not share_ctx:
                continue
            try:
                if provider == "baidu":
                    transfer_path = str(share_ctx.get("baidu_transfer_path") or "").strip()
                    if not transfer_path:
                        continue
                    await delete_baidu_home_file(
                        cookie=str(self.store.baidu_login.cookie or "").strip(),
                        path=transfer_path,
                    )
                else:
                    access_token = await self._ensure_baidu_openapi_access_token()
                    await delete_baidu_openapi_transfer_file(
                        access_token=access_token,
                        share_ctx=share_ctx,
                        file_id=str(member.file_id or ""),
                    )
            except Exception as exc:
                config.logger.warning("清理百度转存文件失败 task=%s: %s", member.task_id, exc)

    async def _cleanup_quark_transfer_files(self, members: Sequence[TianyiTaskRecord]) -> None:
        """安装结束后清理夸克网盘转存文件（尽力而为，失败不影响安装结果）。

        同一分享的分卷任务各自持久化了一份 share_ctx 快照，这里合并 saved_fids
        后只调用一次 clean，避免重复删除同一批转存文件。
        """
        quark_members = [member for member in members if str(member.provider or "") == "quark"]
        if not quark_members:
            return
        cookie = str(self.store.quark_login.cookie or "").strip()
        if not cookie:
            return
        contexts = [
            member.share_ctx
            for member in quark_members
            if isinstance(member.share_ctx, dict) and member.share_ctx
        ]
        if not contexts:
            return
        merged_fids: Dict[str, Any] = {}
        for share_ctx in contexts:
            raw_saved = share_ctx.get("saved_fids")
            if isinstance(raw_saved, dict):
                for key, value in raw_saved.items():
                    if str(value or "").strip():
                        merged_fids[str(key)] = value
            elif isinstance(raw_saved, list):
                for index, value in enumerate(raw_saved):
                    if str(value or "").strip():
                        merged_fids[f"f{index}"] = value
        if not merged_fids:
            return
        cleanup_ctx = dict(contexts[0])
        cleanup_ctx["saved_fids"] = merged_fids
        try:
            result = await cleanup_quark_transfer(cookie, cleanup_ctx)
        except Exception as exc:  # cleanup_quark_transfer 本身不抛，这里只兜底
            config.logger.warning("清理夸克转存文件异常: %s", _redact_text(str(exc))[:300])
            return
        if not bool(result.get("ok")):
            config.logger.warning(
                "清理夸克转存文件失败: %s", _redact_text(str(result.get("error") or ""))[:300]
            )
            return
        for member in quark_members:
            if isinstance(member.share_ctx, dict):
                member.share_ctx["saved_fids"] = {}
        config.logger.info("已清理夸克转存文件 %s 个", _safe_int(result.get("deleted"), 0))

    def _quarantine_stale_aria2_sidecars(self, paths: Sequence[str]) -> bool:
        """把已完成文件旁残留的 .aria2 控制文件改名隔离，返回是否处理过。"""
        moved = 0
        for raw in paths:
            path = str(raw or "").strip()
            if not path:
                continue
            sidecar = f"{path}.aria2"
            if not os.path.isfile(sidecar):
                continue
            target = f"{sidecar}.stale-{_now_wall_ts()}"
            try:
                os.replace(sidecar, target)
                moved += 1
            except Exception as exc:
                config.logger.warning("隔离残留 aria2 控制文件失败 %s: %s", sidecar, exc)
        return moved > 0

    async def _wait_payload_settled(
        self,
        paths: Sequence[str],
        *,
        timeout_seconds: float = 30.0,
        poll_seconds: float = 0.5,
        stable_required: int = 2,
    ) -> Tuple[bool, str]:
        """等待 aria2 释放控制文件、且文件大小连续两次不变，再开始解压。

        aria2 报 complete 后仍可能在做写盘收尾；直接解压有概率读到半写入文件。
        """
        normalized = [str(path or "").strip() for path in paths if str(path or "").strip()]
        if not normalized:
            return True, ""
        deadline = time.monotonic() + max(0.5, float(timeout_seconds))
        previous_sizes: Optional[Tuple[int, ...]] = None
        stable_hits = 0
        while time.monotonic() < deadline:
            if any(os.path.exists(f"{path}.aria2") for path in normalized):
                previous_sizes = None
                stable_hits = 0
            else:
                sizes: List[int] = []
                for path in normalized:
                    try:
                        sizes.append(int(os.path.getsize(path)) if os.path.isfile(path) else -1)
                    except Exception:
                        sizes.append(-1)
                current = tuple(sizes)
                if (
                    previous_sizes is not None
                    and current == previous_sizes
                    and all(size >= 0 for size in current)
                ):
                    stable_hits += 1
                    if stable_hits >= max(1, int(stable_required)):
                        return True, ""
                else:
                    stable_hits = 0
                previous_sizes = current
            await asyncio.sleep(max(0.05, float(poll_seconds)))
        return False, "下载文件仍在写入或收尾中（.aria2 控制文件未释放），请稍后重试"

    def _precheck_archive_payload(self, archive_path: str) -> Tuple[bool, str]:
        """解压前的最小预检：空文件 / HTML 错误页。"""
        path = str(archive_path or "").strip()
        if not path or not os.path.isfile(path):
            return False, "归档文件不存在"
        try:
            size = max(0, int(os.path.getsize(path)))
        except Exception as exc:
            return False, f"无法读取归档文件大小: {exc}"
        if size <= 0:
            return False, "归档文件为空，疑似下载未完成"
        try:
            with open(path, "rb") as handle:
                header = handle.read(64)
        except Exception as exc:
            return False, f"无法读取归档文件头: {exc}"
        lowered = header.lower().lstrip()
        if lowered.startswith(b"<!doctype") or lowered.startswith(b"<html") or b"<html" in lowered[:32]:
            return False, "下载内容疑似网页错误页（登录可能已失效），请重新登录后移除任务重下"
        return True, ""

    async def _schedule_archive_repair(self, task: TianyiTaskRecord, reason: str) -> bool:
        """归档校验失败：隔离坏文件并用原直链重下一次（每任务仅一次）。"""
        if int(self._readd_attempts.get(task.task_id, 0)) >= 1:
            return False
        self._readd_attempts[task.task_id] = 1
        try:
            await self.aria2.remove(task.gid)
        except Exception:
            pass
        self._quarantine_download_file(task, "archive-invalid")
        if not await self._readd_task_download(task, consume_attempt=False):
            return False
        task.status = "waiting"
        task.progress = 0.0
        task.speed = 0
        task.post_processed = False
        task.install_status = "waiting"
        task.install_message = f"{reason}，已自动重新下载"
        task.updated_at = _now_wall_ts()
        config.logger.info("Archive validation failed, re-download scheduled task=%s", task.task_id)
        return True

    async def _install_payload(
        self,
        task: TianyiTaskRecord,
        target_dir: str,
        *,
        bundle_index: Optional[Dict[str, Tuple[Any, bool]]] = None,
    ) -> Tuple[bool, str]:
        """把单个文件包解压/复制到目标目录（不写记录、不注册 Steam）。"""
        local_path = self._task_local_path(task)
        if not local_path or not os.path.isfile(local_path):
            return False, "下载文件不存在，无法安装"

        bundle_entry = (bundle_index or {}).get(local_path)
        archive_set = bundle_entry[0] if bundle_entry else None
        part_paths = (
            [str(part.path) for part in archive_set.parts]
            if archive_set is not None
            else [local_path]
        )

        settled, settle_message = await self._wait_payload_settled(part_paths)
        if not settled:
            # 大文件在 SD 卡上可能已经完整，但 aria2 的 .aria2 控制文件
            # 还没释放；文件大小已匹配时把它隔离，避免用户看到一次假失败。
            if self._file_matches_expected_size(task):
                if self._quarantine_stale_aria2_sidecars(part_paths):
                    settled = True
                    settled_message_note = "已清理残留的 aria2 控制文件"
                    config.logger.info(
                        "清理残留 aria2 控制文件 task=%s: %s",
                        task.task_id,
                        settled_message_note,
                    )
            if not settled:
                raise InstallRetryable(settle_message)

        task.install_status = "installing"
        task.install_message = "正在安装..."
        task.updated_at = _now_wall_ts()

        if self._is_archive_file(local_path) or archive_set is not None:
            ok, reason = self._precheck_archive_payload(local_path)
            if not ok:
                return False, reason

            # 解压前用 `7z t` 做完整性校验；失败先自动重下一次。
            verified, verify_reason = await asyncio.to_thread(self.seven_zip.test_archive, local_path)
            if not verified:
                if await self._schedule_archive_repair(task, verify_reason):
                    raise ArchiveRepairScheduled(task.install_message)
                return False, verify_reason

            # 解压前先检查剩余空间（多分卷按所有分卷之和估算）。
            archive_size = 0
            for part_path in part_paths:
                try:
                    if os.path.isfile(part_path):
                        archive_size += max(0, int(os.path.getsize(part_path)))
                except Exception:
                    continue
            if archive_size <= 0:
                try:
                    archive_size = max(0, int(os.path.getsize(local_path)))
                except Exception:
                    archive_size = 0
            free_bytes = _disk_free_bytes(target_dir)
            required_bytes = int(archive_size * EXTRACT_FREE_SPACE_MARGIN)
            if free_bytes < required_bytes:
                return False, (
                    f"安装目录空间不足：至少需要 {_format_size_bytes(required_bytes)}，"
                    f"当前剩余 {_format_size_bytes(free_bytes)}"
                )
            ok, reason = await asyncio.to_thread(
                self._extract_archive_to_dir,
                local_path,
                target_dir,
                force_seven_zip=bool(archive_set) or looks_like_multi_volume_name(local_path),
            )
            if not ok:
                return False, reason
            return True, ""

        # 非压缩包按普通文件归档到安装目录；保留 download_dir 下的相对目录
        # （文件夹分享 / PS1 多碟等依赖目录结构），并校验不越出 target_dir。
        file_name = os.path.basename(local_path)
        dest_file = os.path.join(target_dir, file_name)
        download_dir = str(task.download_dir or "").strip()
        if download_dir:
            try:
                rel = os.path.relpath(
                    os.path.realpath(local_path),
                    os.path.realpath(os.path.expanduser(download_dir)),
                ).replace(os.sep, "/")
            except Exception:
                rel = ""
            if (
                rel
                and rel not in {".", ".."}
                and not rel.startswith("../")
                and not os.path.isabs(rel)
            ):
                # target_dir 已按 openpath 第一段（如 CH097 / 游戏名）命名；
                # 若下载相对路径也以它开头，去掉一层避免出现 CH097/CH097/... 的重复目录。
                rel_parts = rel.split("/")
                target_root_name = os.path.basename(target_dir.rstrip("/\\"))
                if (
                    target_root_name
                    and len(rel_parts) > 1
                    and rel_parts[0] == target_root_name
                ):
                    rel = "/".join(rel_parts[1:])
                candidate = os.path.join(target_dir, *rel.split("/"))
                if _is_within_dir(candidate, target_dir):
                    dest_file = candidate
        try:
            if os.path.realpath(local_path) != os.path.realpath(dest_file):
                parent = os.path.dirname(dest_file)
                if parent:
                    os.makedirs(parent, exist_ok=True)
                shutil.copy2(local_path, dest_file)
        except Exception as exc:
            return False, f"复制安装文件失败: {exc}"
        return True, ""

    def _compute_group_size_bytes(self, members: Sequence[TianyiTaskRecord]) -> int:
        """安装体积：组内所有文件包大小之和（优先用清单里的预期大小）。"""
        total = 0
        for member in members:
            size = max(0, _safe_int(member.file_size, 0))
            if size <= 0:
                path = self._task_local_path(member)
                try:
                    if path and os.path.isfile(path):
                        size = max(0, int(os.path.getsize(path)))
                except Exception:
                    size = 0
            total += size
        return total

    def _schedule_auto_steam_restart(self, game_id: str, game_title: str) -> None:
        """Auto-restart Steam after an install when the user opted in (ROADMAP 9.3)."""
        if not bool(getattr(self.store.settings, "auto_restart_steam", False)):
            return
        existing = getattr(self, "_auto_steam_restart_task", None)
        if existing is not None and not existing.done():
            return
        plugin = getattr(self, "plugin", None)
        restart = getattr(plugin, "_restart_steam_best_effort", None)
        if not callable(restart):
            return

        async def _run() -> None:
            # Let install completion/state save settle before Steam goes down.
            await asyncio.sleep(3)
            try:
                result = await asyncio.to_thread(restart)
                config.logger.info(
                    "auto restart Steam after install game_id=%s title=%s result=%s",
                    game_id,
                    game_title,
                    result,
                )
            except Exception as exc:  # noqa: BLE001 - best effort, never fail install
                config.logger.warning("auto restart Steam after install failed: %s", exc)

        self._auto_steam_restart_task = asyncio.create_task(_run())

    async def _finalize_group_install(
        self,
        *,
        lead: TianyiTaskRecord,
        members: Sequence[TianyiTaskRecord],
        target_dir: str,
    ) -> None:
        """整组文件安装完成后：写已安装记录、注册 Steam、按设置清理安装包。"""
        settings = self.store.settings
        game_id = str(lead.game_id or "").strip()
        game_title = str(lead.game_title or lead.file_name or "未命名游戏")

        installed_size_bytes = self._compute_group_size_bytes(members)
        existing_record = self._find_installed_record(game_id=game_id, install_path=target_dir)
        if installed_size_bytes <= 0 and existing_record is not None:
            installed_size_bytes = max(0, _safe_int(existing_record.size_bytes, 0))

        # 写入安装时的目录指纹，作为后续「已安装游戏更新检测」的基线。
        catalog_signature = ""
        try:
            catalog_entry = self.catalog.get_by_game_id(game_id)
        except Exception:
            catalog_entry = None
        if catalog_entry is not None:
            catalog_signature = catalog_entry_signature(catalog_entry)

        existing_playtime_seconds = 0
        existing_playtime_sessions = 0
        existing_playtime_last_played_at = 0
        existing_playtime_active_started_at = 0
        existing_playtime_active_app_id = 0
        existing_steam_app_id = 0
        if existing_record is not None:
            existing_playtime_seconds = max(0, _safe_int(existing_record.playtime_seconds, 0))
            existing_playtime_sessions = max(0, _safe_int(existing_record.playtime_sessions, 0))
            existing_playtime_last_played_at = max(0, _safe_int(existing_record.playtime_last_played_at, 0))
            existing_playtime_active_started_at = max(0, _safe_int(existing_record.playtime_active_started_at, 0))
            existing_playtime_active_app_id = max(0, _safe_int(existing_record.playtime_active_app_id, 0))
            existing_steam_app_id = max(0, _safe_int(existing_record.steam_app_id, 0))

        self.store.upsert_installed_game(
            TianyiInstalledGame(
                game_id=game_id,
                game_title=game_title,
                install_path=target_dir,
                source_path=self._task_local_path(lead),
                status="installed",
                size_bytes=installed_size_bytes,
                steam_app_id=existing_steam_app_id,
                playtime_seconds=existing_playtime_seconds,
                playtime_sessions=existing_playtime_sessions,
                playtime_last_played_at=existing_playtime_last_played_at,
                playtime_active_started_at=existing_playtime_active_started_at,
                playtime_active_app_id=existing_playtime_active_app_id,
                platform=str(lead.platform or "pc"),
                emulator=emulator_name_for_platform(str(lead.platform or "")),
                catalog_signature=catalog_signature,
            )
        )
        self._invalidate_panel_cache(tasks=True, installed=True)

        message_parts: List[str] = ["安装完成"]
        if len(members) > 1:
            message_parts.append(f"{len(members)} 个文件包")

        steam_result = await self._auto_register_task_to_steam(task=lead, target_dir=target_dir)
        if steam_result.get("ok"):
            app_id = _safe_int(steam_result.get("appid_unsigned"), 0)
            if app_id > 0:
                installed_record = self._find_installed_record(game_id=game_id, install_path=target_dir)
                if installed_record is not None:
                    changed = False
                    if max(0, _safe_int(installed_record.steam_app_id, 0)) != app_id:
                        installed_record.steam_app_id = app_id
                        changed = True
                    for attr in ("rom_path", "launcher_path", "emulator"):
                        value = str(steam_result.get(attr, "") or "")
                        if value and getattr(installed_record, attr, "") != value:
                            setattr(installed_record, attr, value)
                            changed = True
                    if changed:
                        installed_record.updated_at = _now_wall_ts()
                        await asyncio.to_thread(self.store.save)
                        self._invalidate_panel_cache(installed=True)
                self._steam_restart_pending = {
                    "pending": True,
                    "game_id": game_id,
                    "title": game_title,
                    "app_id": app_id,
                    "updated_at": _now_wall_ts(),
                }
                self._schedule_auto_steam_restart(game_id, game_title)
                message_parts.append(
                    f"已写入 Steam 快捷方式（AppID {app_id}）；"
                    "Steam 运行中不会立即刷新，请重启 Steam 后在库中查看"
                )
            else:
                message_parts.append(str(steam_result.get("message") or "已加入 Steam"))
        else:
            reason = str(steam_result.get("message", "") or "").strip() or "未知错误"
            message_parts.append(f"Steam 导入失败: {reason}")
        warning = str(steam_result.get("warning", "") or "").strip()
        if warning:
            message_parts.append(warning)
        for item in list(steam_result.get("setup_messages", []) or []):
            text = str(item or "").strip()
            if text:
                message_parts.append(text)

        if bool(settings.auto_delete_package):
            deleted = 0
            for member in members:
                path = self._task_local_path(member)
                if not path or not os.path.isfile(path):
                    continue
                try:
                    os.remove(path)
                    deleted += 1
                except Exception as exc:
                    message_parts.append(f"删除安装包失败: {exc}")
            if deleted:
                message_parts.append(f"已删除 {deleted} 个下载压缩包")

        # 非主卷（bundled）的 lead 不能被覆盖成 installed：那只是主卷解压出来的分卷文件。
        if str(lead.install_status or "") != "bundled":
            lead.install_status = "installed"
        lead.installed_path = target_dir
        lead.install_message = "，".join(message_parts)
        lead.updated_at = _now_wall_ts()
        for member in members:
            member.installed_path = target_dir
            member.updated_at = _now_wall_ts()
            if member.install_status == "bundled":
                # 非主卷：保持 bundled 语义，不覆盖“由主卷统一解压”的说明。
                continue
            member.install_status = "installed"
            if member.task_id != lead.task_id:
                member.install_message = f"已随「{game_title}」安装完成"

    def _resolve_install_target_dir(self, task: TianyiTaskRecord, install_root: str) -> str:
        """解析任务的目标安装目录。"""
        raw_openpath = str(task.openpath or "").strip().replace("\\", "/")
        if raw_openpath:
            parts = [
                self._sanitize_path_segment(part)
                for part in raw_openpath.split("/")
                if part and part not in {".", ".."}
            ]
            parts = [part for part in parts if part]
            if parts:
                # openpath 仅用于确定游戏根目录，避免把 exe 名当成目录继续拼接。
                root_part = parts[0]
                if len(parts) == 1:
                    stem, ext = os.path.splitext(root_part)
                    if ext:
                        normalized_stem = self._sanitize_path_segment(stem)
                        if normalized_stem:
                            root_part = normalized_stem
                return os.path.join(install_root, root_part)

        title = self._sanitize_path_segment(str(task.game_title or task.file_name or task.game_id or "game"))
        if not title:
            title = "game"
        game_id = self._sanitize_path_segment(str(task.game_id or ""))
        if game_id:
            return os.path.join(install_root, f"{title}_{game_id[:12]}")
        return os.path.join(install_root, title)

    async def _auto_register_task_to_steam(self, *, task: TianyiTaskRecord, target_dir: str) -> Dict[str, Any]:
        """安装完成后自动写入 Steam 快捷方式、Proton 和封面。"""
        platform = str(getattr(task, "platform", "pc") or "pc").strip().lower()
        if emulator_name_for_platform(platform):
            return await self._auto_register_emulator_to_steam(
                task=task,
                target_dir=target_dir,
                platform=platform,
            )

        exe_path = self._resolve_installed_executable_path(task=task, target_dir=target_dir)
        if not exe_path:
            return {"ok": False, "message": "安装目录未找到可执行文件"}

        game_id = str(task.game_id or "").strip()
        # 已保存的启动配置：安装时自动应用（参数追加到 token 后，Proton 覆盖全局）。
        profile_overrides = await self._profile_install_overrides(game_id)
        launch_options = self._profile_install_launch_options(
            game_id or task.task_id or "game",
            str(profile_overrides.get("launch_args") or ""),
        )

        display_name = self._derive_display_title_for_steam(str(task.game_title or task.file_name or "FreedeckCY Game"))

        categories = ""
        try:
            entry = self.catalog.get_by_game_id(game_id)
            if entry is not None:
                categories = str(entry.categories or "")
        except Exception:
            categories = ""

        cover_info: Dict[str, Any] = {}
        try:
            cover_info = await self.resolve_catalog_cover(
                game_id=game_id,
                title=str(task.game_title or display_name),
                categories=categories,
            )
        except Exception as exc:
            config.logger.warning("Resolve catalog cover failed for %s: %s", game_id or display_name, exc)
            cover_info = {}

        cover_landscape = str(cover_info.get("cover_url", "") or "").strip()
        cover_portrait = str(cover_info.get("square_cover_url", "") or "").strip()
        steam_app_id = _safe_int(cover_info.get("app_id"), 0)

        try:
            result = await add_or_update_tianyi_shortcut(
                game_id=game_id or task.task_id,
                display_name=display_name,
                exe_path=exe_path,
                launch_options=launch_options,
                proton_tool=self._profile_install_proton_tool(profile_overrides),
                cover_landscape_url=cover_landscape,
                cover_portrait_url=cover_portrait,
                steam_app_id=steam_app_id,
            )
            if not result.get("ok"):
                config.logger.warning(
                    "Auto add to Steam failed game=%s exe=%s reason=%s",
                    game_id or display_name,
                    exe_path,
                    result.get("message", ""),
                )
            return result
        except Exception as exc:
            config.logger.exception("Auto add to Steam exception game=%s exe=%s", game_id or display_name, exe_path)
            return {"ok": False, "message": str(exc)}

    async def _auto_register_emulator_to_steam(
        self,
        *,
        task: TianyiTaskRecord,
        target_dir: str,
        platform: str,
    ) -> Dict[str, Any]:
        """模拟器资源：生成启动脚本并注册原生 Linux 快捷方式（不写 Proton 映射）。"""
        rom_path = find_rom_file(
            target_dir,
            open_path=str(task.openpath or ""),
            platform_name=platform,
            strict=True,
            title=str(task.game_title or ""),
        )
        cia_files: List[Path] = []
        if not rom_path and str(platform).lower() == "3ds":
            try:
                cia_files = sorted(
                    {path for path in Path(target_dir).rglob("*.cia") if path.is_file()},
                    key=lambda path: (len(str(path)), str(path)),
                )
            except Exception:
                cia_files = []
        if not rom_path and not cia_files:
            return {
                "ok": False,
                "message": f"安装目录未找到可唯一定位的 {str(platform).upper()} ROM 或 .cia，请检查目录/openpath",
            }
        try:
            command = await ensure_emulator(platform, self.plugin_dir)
        except Exception as exc:
            return {"ok": False, "message": f"模拟器不可用: {exc}"}

        if cia_files:
            setup_messages: List[str] = []
            try:
                setup_messages = await asyncio.to_thread(
                    setup_emulator,
                    platform,
                    command,
                    seven_zip=self.seven_zip,
                )
            except Exception as exc:
                setup_messages = [f"模拟器初始化失败: {exc}"]
            env = dict(os.environ)
            # Azahar --install 在 Qt 前端内执行；Decky 后端无 DISPLAY，
            # 必须用 offscreen，否则 QApplication 初始化就会退出。
            env["QT_QPA_PLATFORM"] = "offscreen"
            env["SDL_VIDEODRIVER"] = "dummy"
            installed = 0
            failures: List[str] = []
            for cia_path in cia_files:
                try:
                    process = await asyncio.to_thread(
                        subprocess.run,
                        [*command, "--install", str(cia_path)],
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                        timeout=600,
                        env=env,
                    )
                    if process.returncode == 0:
                        installed += 1
                    else:
                        output = (process.stdout or b"").decode("utf-8", "replace").strip()
                        failures.append(f"{cia_path.name}: {output[:160] or f'exit={process.returncode}'}")
                except Exception as exc:
                    failures.append(f"{cia_path.name}: {exc}")
            if installed <= 0:
                return {
                    "ok": False,
                    "message": "Azahar CIA 自动安装失败：" + "；".join(failures[:3]),
                }
            message = f"CIA 已自动安装到 Azahar：{installed} 个"
            if failures:
                message += f"（失败 {len(failures)} 个）"
            message += "；请从 Azahar 游戏列表启动"
            if setup_messages:
                message += "；" + "，".join(str(item) for item in setup_messages[:3] if str(item).strip())
            return {"ok": True, "appid_unsigned": 0, "message": message}

        spec = get_spec(platform)
        setup_messages: List[str] = []
        try:
            setup_messages = await asyncio.to_thread(
                setup_emulator,
                platform,
                command,
                seven_zip=self.seven_zip,
            )
        except Exception as exc:
            setup_messages = [f"模拟器初始化失败: {exc}"]

        # 已保存的启动配置：模拟器额外参数/环境变量直接写进启动脚本。
        profile_overrides = await self._profile_install_overrides(str(task.game_id or ""))
        wrapper_path = os.path.join(target_dir, "launch-freedeckcy.sh")
        try:
            create_launch_wrapper(
                command=command,
                rom_path=rom_path,
                wrapper_path=wrapper_path,
                platform_name=platform,
                extra_args=profile_overrides.get("emulator_args") or "",
                env=profile_overrides.get("env") or {},
            )
        except Exception as exc:
            return {"ok": False, "message": f"生成启动脚本失败: {exc}"}

        game_id = str(task.game_id or "").strip()
        launch_token = re.sub(r"[^a-zA-Z0-9._-]+", "_", game_id or task.task_id or "game").strip("_")
        if not launch_token:
            launch_token = "game"
        # 启动脚本会忽略 Steam 传入的参数；token 仅用于卸载时定位快捷方式。
        launch_options = f"freedeckcy:tianyi:{launch_token}"
        display_name = self._derive_display_title_for_steam(
            str(task.game_title or task.file_name or "FreedeckCY GBA")
        )
        categories = ""
        try:
            entry = self.catalog.get_by_game_id(game_id)
            if entry is not None:
                categories = str(entry.categories or "")
        except Exception:
            categories = ""

        cover_info: Dict[str, Any] = {}
        try:
            cover_info = await self.resolve_catalog_cover(
                game_id=game_id,
                title=str(task.game_title or display_name),
                categories=categories,
            )
        except Exception as exc:
            config.logger.warning("Resolve emulator cover failed for %s: %s", game_id or display_name, exc)

        try:
            result = await add_or_update_tianyi_shortcut(
                game_id=game_id or task.task_id,
                display_name=display_name,
                exe_path=wrapper_path,
                launch_options=launch_options,
                proton_tool="none",
                cover_landscape_url=str(cover_info.get("cover_url", "") or ""),
                cover_portrait_url=str(cover_info.get("square_cover_url", "") or ""),
                steam_app_id=_safe_int(cover_info.get("app_id"), 0),
            )
            if not result.get("ok"):
                config.logger.warning(
                    "Auto add emulator game to Steam failed game=%s exe=%s reason=%s",
                    game_id or display_name,
                    wrapper_path,
                    result.get("message", ""),
                )
            result["rom_path"] = rom_path
            result["launcher_path"] = wrapper_path
            result["emulator"] = spec.adapter if spec else emulator_name_for_platform(platform)
            if setup_messages:
                result["setup_messages"] = setup_messages
            return result
        except Exception as exc:
            config.logger.exception("Auto add emulator game to Steam exception game=%s", game_id or display_name)
            return {"ok": False, "message": str(exc)}

    def _derive_display_title_for_steam(self, title: str) -> str:
        """优先取中文标题片段。"""
        raw = " ".join(str(title or "").replace("\u3000", " ").split())
        if not raw:
            return "FreedeckCY Game"

        parts = [part.strip() for part in re.split(r"[\\/|｜丨]+", raw) if part and part.strip()]
        if not parts:
            return raw

        for part in parts:
            if re.search(r"[\u4e00-\u9fff]", part):
                return part
        return parts[0]

    def _find_declared_executable(self, root_dir: str, declared: str) -> str:
        """按目录里的 executable_name 定位启动文件；找不到返回空。"""
        root = os.path.realpath(os.path.expanduser(str(root_dir or "").strip()))
        raw = str(declared or "").strip().replace("\\", "/").strip("/")
        if not root or not raw or not os.path.isdir(root):
            return ""
        parts = [part for part in raw.split("/") if part and part not in {".", ".."}]
        if not parts or ".." in parts:
            return ""
        candidate = os.path.realpath(os.path.join(root, *parts))
        if os.path.isfile(candidate) and _is_within_dir(candidate, root):
            return candidate
        leaf = parts[-1]
        matched = self._find_path_by_leaf_name(root, leaf, max_depth=8)
        if matched and _is_within_dir(matched, root):
            return matched
        return ""

    def _resolve_installed_executable_path(self, *, task: TianyiTaskRecord, target_dir: str) -> str:
        """基于 openpath 优先定位安装后的可执行文件。"""
        root = os.path.realpath(os.path.expanduser(str(target_dir or "").strip()))
        if not root or not os.path.isdir(root):
            return ""

        declared = str(getattr(task, "executable_name", "") or "").strip()
        if declared:
            declared_path = self._find_declared_executable(root, declared)
            if declared_path:
                return declared_path

        raw_openpath = str(task.openpath or "").strip().replace("\\", "/")
        if raw_openpath:
            parts = [
                self._sanitize_path_segment(part)
                for part in raw_openpath.split("/")
                if part and part not in {".", ".."}
            ]
            parts = [part for part in parts if part]

            if parts:
                rel_parts = parts[1:] if len(parts) > 1 else parts
                if rel_parts:
                    candidate = os.path.realpath(os.path.join(root, *rel_parts))
                    if os.path.isfile(candidate):
                        return candidate
                    leaf = rel_parts[-1]
                    matched_leaf = self._find_path_by_leaf_name(root, leaf, max_depth=8)
                    if matched_leaf:
                        return matched_leaf

        fallback = self._find_first_executable_candidate(root, max_depth=8)
        if fallback:
            return fallback
        return ""

    def _find_path_by_leaf_name(self, root_dir: str, leaf_name: str, max_depth: int = 6) -> str:
        """在目录树中按文件名查找（大小写不敏感）。"""
        root = os.path.realpath(os.path.expanduser(str(root_dir or "").strip()))
        leaf = str(leaf_name or "").strip().lower()
        if not root or not leaf or not os.path.isdir(root):
            return ""

        base_depth = root.count(os.sep)
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.count(os.sep) - base_depth
            if depth >= max_depth:
                dirnames[:] = []
            for name in filenames:
                if str(name).lower() != leaf:
                    continue
                return os.path.realpath(os.path.join(dirpath, name))
        return ""

    def _find_first_executable_candidate(self, root_dir: str, max_depth: int = 6) -> str:
        """回退查找首个可执行文件候选（优先 .exe）。"""
        root = os.path.realpath(os.path.expanduser(str(root_dir or "").strip()))
        if not root or not os.path.isdir(root):
            return ""

        best_path = ""
        best_rank: Tuple[int, int, int] = (9, 999, 99999)
        base_depth = root.count(os.sep)

        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath.count(os.sep) - base_depth
            if depth >= max_depth:
                dirnames[:] = []

            for name in filenames:
                lower = str(name).lower()
                ext_rank = 9
                if lower.endswith(".exe"):
                    ext_rank = 0
                elif lower.endswith(".bat") or lower.endswith(".cmd"):
                    ext_rank = 1
                elif lower.endswith(".sh") or lower.endswith(".x86_64"):
                    ext_rank = 2
                elif lower.endswith(".appimage"):
                    ext_rank = 3
                else:
                    continue

                candidate = os.path.realpath(os.path.join(dirpath, name))
                rank = (ext_rank, max(0, depth), len(candidate))
                if rank < best_rank:
                    best_rank = rank
                    best_path = candidate

        return best_path

    def _sanitize_path_segment(self, text: str) -> str:
        """清理路径片段，避免非法字符。"""
        raw = str(text or "").strip()
        if not raw:
            return ""
        cleaned_chars: List[str] = []
        for ch in raw:
            if ord(ch) < 32:
                continue
            if ch in '<>:"/\\|?*':
                continue
            cleaned_chars.append(ch)
        value = "".join(cleaned_chars).strip().strip(".")
        return value

    def _is_archive_file(self, file_path: str) -> bool:
        """判断文件是否为支持的压缩包（含多分卷命名）。"""
        normalized = str(file_path or "").strip().lower()
        if any(normalized.endswith(ext) for ext in ARCHIVE_SUFFIXES):
            return True
        # game.7z.001 / game.part1.rar / game.z01 / game.r00 这类分卷
        return looks_like_multi_volume_name(file_path)

    def _safe_extract_tar(self, archive_path: str, staging_dir: str) -> None:
        """安全解压 tar 系归档：拒绝绝对路径、..、链接/设备文件。"""
        with tarfile.open(archive_path, "r:*") as archive:
            for member in archive.getmembers():
                name = str(member.name or "").replace("\\", "/")
                parts = [part for part in name.split("/") if part not in {"", "."}]
                if name.startswith("/") or ".." in parts:
                    raise ValueError(f"压缩包包含越界路径: {name[:200]}")
                if member.issym() or member.islnk() or member.isdev():
                    raise ValueError(f"压缩包包含链接/设备文件，已拒绝: {name[:200]}")
            try:
                archive.extractall(staging_dir, filter="data")
            except TypeError:
                # Python < 3.12 没有 filter；上面的成员校验已挡住链接与越界路径。
                archive.extractall(staging_dir)

    @staticmethod
    def _assert_staging_safe(staging_dir: str) -> None:
        """解压后再次确认 staging 中没有符号链接。"""
        for dirpath, dirnames, filenames in os.walk(staging_dir, followlinks=False):
            for name in list(dirnames) + list(filenames):
                path = os.path.join(dirpath, name)
                if os.path.islink(path):
                    raise ValueError(f"压缩包包含符号链接，已拒绝: {os.path.relpath(path, staging_dir)[:200]}")

    def _extract_archive_to_dir(
        self,
        archive_path: str,
        target_dir: str,
        *,
        force_seven_zip: bool = False,
    ) -> Tuple[bool, str]:
        """解压压缩包到目标目录。

        多分卷归档（如 .7z.001）必须交给 7z 统一处理，不能按扩展名走 shutil。
        """
        normalized = str(archive_path or "").strip().lower()
        try:
            os.makedirs(target_dir, exist_ok=True)
        except Exception as exc:
            return False, f"创建安装目录失败: {exc}"

        parent_dir = os.path.dirname(target_dir)
        staging_parent = parent_dir if parent_dir and os.path.isdir(parent_dir) else None
        try:
            staging_dir = tempfile.mkdtemp(prefix="freedeckcy_extract_", dir=staging_parent)
        except Exception:
            staging_dir = tempfile.mkdtemp(prefix="freedeckcy_extract_")

        try:
            if force_seven_zip or normalized.endswith(".7z") or normalized.endswith(".rar"):
                try:
                    self.seven_zip.extract_archive(archive_path, staging_dir)
                except SevenZipError as exc:
                    return False, str(exc)
                except Exception as exc:
                    return False, f"7z 解压异常: {exc}"
            else:
                try:
                    if normalized.endswith((".tar", ".tgz", ".tar.gz", ".tbz2", ".tar.bz2", ".tar.xz", ".txz")):
                        self._safe_extract_tar(archive_path, staging_dir)
                    else:
                        shutil.unpack_archive(archive_path, staging_dir)
                except Exception as exc:
                    return False, f"解压失败: {exc}"

            try:
                self._assert_staging_safe(staging_dir)
                self._merge_extracted_content(staging_dir, target_dir)
            except Exception as exc:
                return False, f"整理解压目录失败: {exc}"
            return True, ""
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)

    def _merge_extracted_content(self, staging_dir: str, target_dir: str) -> None:
        """将临时解压目录内容合并到目标目录，并尽量去掉一层包内同名根目录。"""
        if not staging_dir or not os.path.isdir(staging_dir):
            return
        os.makedirs(target_dir, exist_ok=True)

        entries = [name for name in os.listdir(staging_dir) if name not in {".", ".."}]
        if not entries:
            return

        source_root = staging_dir
        target_base = os.path.basename(os.path.normpath(target_dir))
        preferred = os.path.join(staging_dir, target_base)
        if target_base and os.path.isdir(preferred) and not os.path.islink(preferred):
            source_root = preferred
        else:
            dir_entries = [
                name for name in entries
                if os.path.isdir(os.path.join(staging_dir, name)) and not os.path.islink(os.path.join(staging_dir, name))
            ]
            file_entries = [
                name for name in entries
                if not (os.path.isdir(os.path.join(staging_dir, name)) and not os.path.islink(os.path.join(staging_dir, name)))
            ]
            if len(dir_entries) == 1 and not file_entries:
                source_root = os.path.join(staging_dir, dir_entries[0])

        for name in os.listdir(source_root):
            source_path = os.path.join(source_root, name)
            target_path = os.path.join(target_dir, name)
            self._merge_path(source_path, target_path)

    def _merge_path(self, source_path: str, target_path: str) -> None:
        """将 source_path 合并到 target_path，目录递归合并，文件冲突时覆盖。"""
        if os.path.islink(source_path):
            raise ValueError("拒绝合并符号链接")
        if not os.path.exists(source_path):
            return

        if not os.path.exists(target_path):
            shutil.move(source_path, target_path)
            return

        source_is_dir = os.path.isdir(source_path) and not os.path.islink(source_path)
        target_is_dir = os.path.isdir(target_path) and not os.path.islink(target_path)
        if source_is_dir and target_is_dir:
            for child in os.listdir(source_path):
                self._merge_path(
                    os.path.join(source_path, child),
                    os.path.join(target_path, child),
                )
            try:
                os.rmdir(source_path)
            except Exception:
                pass
            return

        if target_is_dir:
            shutil.rmtree(target_path, ignore_errors=True)
        else:
            try:
                os.remove(target_path)
            except Exception:
                pass
        shutil.move(source_path, target_path)
