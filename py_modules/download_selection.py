"""安装计划里的文件选择与路径清洗（从 install_flow 抽出的纯函数）。

只做 ResolvedFile 选择、目录归属判断和相对路径清洗，不访问网络、不写文件；
install_flow / install_post_flow 共用，避免 install_flow mixin 超过行数预算。
"""

from __future__ import annotations

import copy
import os
import re
from typing import Any, Dict, List, Optional, Sequence, Tuple

from emulator_manager import get_spec
from quark_client import QuarkApiError, walk_quark_share_files
from service_common import _safe_int
from tianyi_client import ResolvedFile, TianyiApiError


def pick_emulator_file_without_openpath(
    files: Sequence[Any],
    platform: str,
    game_title: str,
) -> Optional[Any]:
    """openpath 缺失时，从分享文件列表中挑选最可能的目标 ROM/压缩包。"""
    spec = get_spec(platform)
    rom_exts = tuple(str(item).lower() for item in (getattr(spec, "rom_extensions", ()) or ()))
    archive_exts = (".zip", ".7z", ".rar", ".tar", ".tgz", ".tar.gz", ".tar.bz2", ".tar.xz")
    title_tokens = {
        token
        for token in re.split(r"[^0-9a-z\u4e00-\u9fff]+", str(game_title or "").lower())
        if token
    }

    def _candidate_rank(file_item: Any) -> tuple:
        name = os.path.basename(str(getattr(file_item, "name", "") or "").replace("\\", "/"))
        lower = name.lower()
        if any(lower.endswith(ext) for ext in rom_exts):
            group = 0
        elif any(lower.endswith(ext) for ext in archive_exts):
            group = 1
        else:
            group = 2
        title_hits = sum(1 for token in title_tokens if token in lower)
        return (group, -title_hits, -max(0, int(getattr(file_item, "size", 0) or 0)), lower)

    files_only = [item for item in files if not getattr(item, "is_folder", False)]
    graded = [
        (rank, item)
        for item in files_only
        for rank in (_candidate_rank(item),)
        if rank[0] < 2
    ]
    pool = [item for _rank, item in sorted(graded, key=lambda entry: entry[0])]
    if not pool and len(files_only) == 1:
        pool = files_only
    return pool[0] if pool else None


def resolved_item_rel_path(item: Any) -> str:
    """ResolvedFile 在分享内的相对路径（不带前导 /；用于目录归属与唯一落盘名）。"""
    is_folder = bool(getattr(item, "is_folder", False))
    raw_path = str(getattr(item, "path", "") or "").replace("\\", "/").strip().strip("/")
    folder_path = str(getattr(item, "folder_path", "") or "").replace("\\", "/").strip().strip("/")
    name = str(getattr(item, "name", "") or "").replace("\\", "/").strip().strip("/")
    if raw_path:
        if not is_folder and name and os.path.basename(raw_path).lower() != name.lower():
            # 兼容只填了父目录的旧数据：叶子路径必须以文件名结尾。
            return f"{raw_path}/{name}".strip("/")
        return raw_path
    if folder_path and name:
        return f"{folder_path}/{name}"
    return name


def resolved_item_under_folder(item: Any, prefix: str) -> bool:
    """item 是否位于 prefix 目录之下（不含 prefix 自身）。"""
    target = str(prefix or "").replace("\\", "/").strip().strip("/").lower()
    if not target:
        return False
    rel = resolved_item_rel_path(item).strip("/").lower()
    if not rel or rel == target:
        return False
    if rel.startswith(target + "/"):
        return True
    folder_path = str(getattr(item, "folder_path", "") or "").replace("\\", "/").strip("/").lower()
    return folder_path == target or folder_path.startswith(target + "/")


def emulator_folder_prefixes(items: Sequence[Any], *, target_key: str, open_target: str) -> List[str]:
    """给定 openpath（文件或目录名），找出模拟器目标目录前缀。"""
    folders = [item for item in items if bool(getattr(item, "is_folder", False))]
    open_rel = str(open_target or "").replace("\\", "/").strip("/")
    if open_rel:
        exact = [
            item
            for item in folders
            if resolved_item_rel_path(item).strip("/").lower() == open_rel.lower()
        ]
        if exact:
            return [resolved_item_rel_path(exact[0])]
    same_name = [
        item
        for item in folders
        if os.path.basename(resolved_item_rel_path(item)).lower() == str(target_key or "").lower()
    ]
    if same_name:
        return [resolved_item_rel_path(same_name[0])]
    # 目录条目缺失（例如扁平返回的百度/旧解析器）时，用 openpath 前缀兜底匹配叶子路径。
    candidates: List[str] = []
    if open_rel:
        candidates.append(open_rel)
        parent = os.path.dirname(open_rel).strip("/")
        if parent:
            candidates.append(parent)
    if target_key:
        candidates.append(str(target_key))
    return [candidate for candidate in dict.fromkeys(candidates) if candidate]


def leaf_matches_folder_target(item: Any, *, target_key: str, open_target: str) -> bool:
    """叶子是否属于 openpath 指向的目录（兼容只有 path 前缀、没有 folder 条目的解析结果）。"""
    if bool(getattr(item, "is_folder", False)):
        return False
    rel = resolved_item_rel_path(item).strip("/").lower()
    if not rel:
        return False
    open_rel = str(open_target or "").replace("\\", "/").strip("/").lower()
    key = str(target_key or "").strip().lower()
    folder_path = str(getattr(item, "folder_path", "") or "").replace("\\", "/").strip("/").lower()
    if open_rel:
        if rel.startswith(open_rel + "/"):
            return True
        if folder_path and (folder_path == open_rel or folder_path.startswith(open_rel + "/")):
            return True
    if key:
        segments = [segment for segment in rel.split("/") if segment]
        if len(segments) >= 2 and key in segments[:-1]:
            return True
        if folder_path and (
            folder_path == key
            or folder_path.endswith("/" + key)
            or ("/" + key + "/") in ("/" + folder_path + "/")
        ):
            return True
    return False


def _clean_filename_segment(value: Any) -> str:
    """清洗单个文件名/路径段：去掉目录部分与控制字符，保留可能合法的 basename。"""
    raw = str(value or "").replace("\\", "/").strip()
    base = os.path.basename(raw).strip()
    return "".join(ch for ch in base if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()


def safe_download_file_name(name: Any, file_id: str) -> str:
    """把分享返回的文件名收敛成单层安全文件名，避免 out/local_path 越界。

    ``name`` 为空/危险时用 ``file-<file_id>`` 兜底；``file_id`` 同样来自远端，
    必须当不可信输入清洗（不能直接拼进文件名）。
    """
    base = _clean_filename_segment(name)
    if base not in {"", ".", ".."}:
        return base
    fallback_id = _clean_filename_segment(file_id)
    if fallback_id in {"", ".", ".."}:
        fallback_id = "file"
    fallback_id = fallback_id[:120]
    base = f"file-{fallback_id}"
    if "/" in base or "\\" in base or base in {"", ".", ".."}:
        base = "file"
    return base


def safe_download_relative_path(name: Any, file_id: str, relative_path: Any = "") -> str:
    """把分享内相对路径收敛成安全的下载相对路径（逐段清洗，绝不越出下载目录）。

    文件夹分享会保留子目录结构（aria2 会为 out 的父目录自动 mkdir），这样同名
    文件不会互相覆盖，多分卷/PS1 多碟等按目录分组的信息也不会丢。
    """
    base_name = safe_download_file_name(name, file_id)
    raw = str(relative_path or "").replace("\\", "/").strip().strip("/")
    segments: List[str] = []
    for segment in raw.split("/") if raw else []:
        cleaned = _clean_filename_segment(segment)
        if cleaned in {"", ".", ".."}:
            continue
        segments.append(cleaned)
    if not segments:
        return base_name
    # 旧数据可能只填了目录前缀：末段无扩展名而文件名有扩展名时补上文件名。
    if raw.endswith("/") or (
        not os.path.splitext(segments[-1])[1] and os.path.splitext(base_name)[1]
    ):
        segments.append(base_name)
    # 最终再过滤一次，确保没有任何路径段是 ".." 或空段（纵深防御）。
    safe_segments = [seg for seg in segments if seg not in {"", ".", ".."} and "/" not in seg]
    if not safe_segments:
        return base_name
    return "/".join(safe_segments)


async def expand_quark_folder_entries(
    provider: str,
    share_ctx: Dict[str, Any],
    resolved: Any,
    cookie: str,
) -> int:
    """兜底：解析器只返回 folder 条目时，用夸克 walker 幂等展开出叶子文件。

    新解析器会直接返回 folder + 整棵子树的叶子（此时调用方不应再进这里）；
    这里只处理旧版/回退结果，避免“只有目录 → 未找到可下载文件”。
    """
    if provider != "quark" or not cookie or not isinstance(share_ctx, dict):
        return 0
    try:
        entries = await walk_quark_share_files(cookie, share_ctx, max_depth=12, max_files=2000)
    except QuarkApiError as exc:
        diagnostics = dict(getattr(exc, "diagnostics", {}) or {})
        diagnostics.setdefault("stage", exc.stage or "quark_walk")
        diagnostics.setdefault("provider", "quark")
        if exc.code is not None:
            diagnostics.setdefault("code", exc.code)
        raise TianyiApiError(f"夸克网盘文件夹展开失败：{exc}", diagnostics=diagnostics) from exc
    if not entries:
        return 0

    raw_ctx_files = share_ctx.get("files")
    ctx_files = raw_ctx_files if isinstance(raw_ctx_files, list) else []
    by_fid = {
        str(entry.get("fid") or "").strip(): entry
        for entry in ctx_files
        if isinstance(entry, dict) and str(entry.get("fid") or "").strip()
    }
    for entry in entries:
        fid = str(entry.get("fid") or "").strip()
        if not fid:
            continue
        if fid not in by_fid:
            ctx_files.append(entry)
            by_fid[fid] = entry
        else:
            existing = by_fid[fid]
            if isinstance(existing, dict):
                existing.setdefault("relative_path", entry.get("relative_path", ""))
    share_ctx["files"] = ctx_files

    known_ids = {
        str(getattr(item, "file_id", "") or "").strip()
        for item in list(getattr(resolved, "files", []) or [])
    }
    added = 0
    for entry in entries:
        fid = str(entry.get("fid") or "").strip()
        if not fid or fid in known_ids:
            continue
        relative = str(entry.get("relative_path") or entry.get("file_name") or "").strip()
        resolved.files.append(
            ResolvedFile(
                file_id=fid,
                name=str(entry.get("file_name") or fid),
                size=max(0, _safe_int(entry.get("size"), 0)),
                is_folder=False,
                path=relative,
                folder_path=os.path.dirname(relative).replace("\\", "/"),
            )
        )
        known_ids.add(fid)
        added += 1
    return added


def select_plan_files(
    available_files: Sequence[Any],
    *,
    emulator: bool,
    rom_target: str,
    open_path: str,
    file_ids: Optional[Sequence[str]] = None,
    platform: str = "pc",
    game_title: str = "",
) -> Tuple[List[Any], str, str]:
    """根据平台/openpath/file_ids 选出 plan 实际要下载的叶子文件。

    返回 ``(files, open_path, rom_target)``；文件夹目标（如 PS3 CH097）会收集其
    下全部叶子，PC 无选择时取全部叶子。纯函数，不访问网络。
    """
    files: List[Any] = []
    if emulator and not rom_target:
        # 兼容目录里 openpath 缺失/为空的模拟器资源：在解析出的文件列表中自动挑选。
        chosen = pick_emulator_file_without_openpath(available_files, platform, game_title)
        if chosen is None:
            leaf_names = [
                os.path.basename(str(getattr(item, "name", "") or ""))
                for item in available_files
                if not getattr(item, "is_folder", False)
            ]
            folder_count = sum(
                1 for item in available_files if getattr(item, "is_folder", False)
            )
            folder_hint = (
                f"；已扫描到 {folder_count} 个文件夹但未展开出可下载文件"
                if folder_count and not leaf_names
                else ""
            )
            sample = "、".join(leaf_names)[:300]
            raise TianyiApiError(
                "资源缺少 ROM 文件名（openpath），且分享中无法自动识别 ROM/压缩包"
                + folder_hint
                + (f"；已扫描：{sample}" if sample else "")
            )
        chosen_name = resolved_item_rel_path(chosen) or str(getattr(chosen, "name", "") or "")
        chosen_name = chosen_name.replace("\\", "/").strip("/")
        open_path = chosen_name
        rom_target = os.path.basename(chosen_name)

    if emulator:
        target_key = os.path.basename(str(rom_target or "").replace("\\", "/").strip().strip("/")).lower()
        open_target = str(open_path or "").replace("\\", "/").strip().strip("/")
        leaves = [
            file_item
            for file_item in available_files
            if not bool(getattr(file_item, "is_folder", False))
        ]
        matched = [
            file_item
            for file_item in leaves
            if target_key
            and (
                os.path.basename(resolved_item_rel_path(file_item)).lower() == target_key
                or os.path.basename(str(getattr(file_item, "name", "") or "")).lower() == target_key
            )
        ]
        if matched:
            files = matched[:1]
        else:
            # openpath 指向文件夹（如 PS3 的 CH097）：收集该目录下全部叶子文件。
            folder_prefixes = emulator_folder_prefixes(
                available_files, target_key=target_key, open_target=open_target
            )
            under_folder = [
                file_item
                for file_item in leaves
                if any(
                    resolved_item_under_folder(file_item, prefix) for prefix in folder_prefixes
                )
                or leaf_matches_folder_target(
                    file_item, target_key=target_key, open_target=open_target
                )
            ]
            if under_folder:
                files = under_folder
            else:
                sample = "、".join(
                    resolved_item_rel_path(file_item)
                    or str(getattr(file_item, "name", "") or "")
                    for file_item in leaves
                )[:300]
                raise TianyiApiError(
                    f"分享中没有找到 ROM「{rom_target}」，可能资源包已更新。"
                    + (f" 已扫描示例：{sample}" if sample else "")
                )
    else:
        selected = {str(v).strip() for v in (file_ids or []) if str(v).strip()}
        leaves = [
            file_item
            for file_item in available_files
            if not bool(getattr(file_item, "is_folder", False))
        ]
        if selected:
            files = [
                item
                for item in leaves
                if str(getattr(item, "file_id", "") or "").strip() in selected
            ]
            selected_folder_prefixes = [
                resolved_item_rel_path(item)
                for item in available_files
                if bool(getattr(item, "is_folder", False))
                and str(getattr(item, "file_id", "") or "").strip() in selected
            ]
            if selected_folder_prefixes:
                selected_ids = {str(getattr(item, "file_id", "") or "") for item in files}
                for leaf in leaves:
                    leaf_id = str(getattr(leaf, "file_id", "") or "")
                    if leaf_id in selected_ids:
                        continue
                    if any(
                        resolved_item_under_folder(leaf, prefix)
                        for prefix in selected_folder_prefixes
                    ):
                        files.append(leaf)
                        selected_ids.add(leaf_id)
        else:
            files = leaves

    if not files:
        folder_count = sum(
            1 for item in available_files if bool(getattr(item, "is_folder", False))
        )
        if folder_count:
            raise TianyiApiError(
                f"分享中只解析到 {folder_count} 个文件夹，未获取到可下载文件；"
                "可能是空目录、解析被截断，或旧版解析器未展开子目录，请重试或更新插件"
            )
        raise TianyiApiError("未找到可下载文件，可能所选条目是目录")
    return files, open_path, rom_target


# 仅用于 RPC 返回（prepare_install / start_install 的 plan）；内部任务持久化仍用
# `_compact_share_ctx`，保留重取直链所需 token（state.json 0600，不下发给前端）。
RPC_SHARE_CTX_KEYS = frozenset(
    {
        "provider",
        "share_id",
        "share_url",
        "canonical_url",
        "share_source",
        "title",
        "total",
        "pages",
        "expires_at",
        "restored_fids",
        "truncated",
        "folders_truncated",
    }
)
RPC_SHARE_FILE_KEYS = frozenset(
    {
        "file_id",
        "fid",
        "name",
        "file_name",
        "size",
        "is_folder",
        "path",
        "folder_path",
        "relative_path",
        "depth",
        "restored_fid",
    }
)


def public_share_file(meta: Any) -> Dict[str, Any]:
    if not isinstance(meta, dict):
        return {}
    return {
        key: copy.deepcopy(value)
        for key, value in meta.items()
        if key in RPC_SHARE_FILE_KEYS
    }


def public_share_ctx(share_ctx: Any) -> Dict[str, Any]:
    """plan RPC 返回的 share_ctx 严格白名单：绝不外发 stoken/bdstoken/randsk/sekey 等。"""
    if not isinstance(share_ctx, dict):
        return {}
    public: Dict[str, Any] = {
        key: copy.deepcopy(value)
        for key, value in share_ctx.items()
        if key in RPC_SHARE_CTX_KEYS
    }
    raw_files = share_ctx.get("files")
    if isinstance(raw_files, dict):
        public["files"] = {
            str(file_id): public_share_file(meta)
            for file_id, meta in raw_files.items()
            if isinstance(meta, dict)
        }
    elif isinstance(raw_files, list):
        public["files"] = [public_share_file(meta) for meta in raw_files if isinstance(meta, dict)]
    elif "files" in share_ctx:
        public["files"] = []
    return public


def plan_truncation_warnings(share_ctx: Any, resolved: Any) -> List[str]:
    """把 share_ctx / resolved.diagnostics 的截断标记转成 plan.warnings。"""
    ctx = share_ctx if isinstance(share_ctx, dict) else {}
    diagnostics = getattr(resolved, "diagnostics", None)
    diag = diagnostics if isinstance(diagnostics, dict) else {}
    truncated = bool(ctx.get("truncated")) or bool(diag.get("truncated"))
    folders_truncated = bool(ctx.get("folders_truncated")) or bool(diag.get("folders_truncated"))
    if not truncated and not folders_truncated:
        return []
    details: List[str] = []
    if folders_truncated:
        details.append("目录过多，仅展开了部分文件夹")
    if truncated:
        details.append("文件过多，仅列出了部分文件")
    message = "分享文件过多，已截断：可能缺少分卷或文件，请确认资源完整或稍后重试"
    if details:
        message += "（" + "；".join(details) + "）"
    return [message]
