#!/usr/bin/env python3
"""Tianyi Cloud smoke test for the pure-Python / Node implementations.

This is an interactive, opt-in tool: it never runs in CI and never prints the
cookie or access token. Use it after logging into cloud.189.cn to validate
upload/list/download on a real account.

`--folder` is interpreted relative to the cloud-save root `freedeckCYCloudSaves`:
`--folder freedeckCYCloudSaves` (default) or
`--folder freedeckCYCloudSaves/<sub>` both work; a leading root segment is
stripped once so it is never duplicated on the server.

Examples:
  FREEDECKCY_COOKIE='...' python3 scripts/cloud_smoke.py check
  FREEDECKCY_COOKIE='...' python3 scripts/cloud_smoke.py list --folder freedeckCYCloudSaves
  FREEDECKCY_COOKIE='...' python3 scripts/cloud_smoke.py upload --file /tmp/test.7z --folder freedeckCYCloudSaves
  FREEDECKCY_COOKIE='...' python3 scripts/cloud_smoke.py download --file-id 123456 --output /tmp/test.7z
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
PY_MODULES = REPO_ROOT / "py_modules"
if str(PY_MODULES) not in sys.path:
    sys.path.insert(0, str(PY_MODULES))

try:  # 让 --help 在没有 aiohttp 的机器上也能用
    import tianyi_client  # noqa: E402
    import tianyi_cloud_upload  # noqa: E402
    from service_common import _redact_text  # noqa: E402
    _IMPORT_ERROR = ""
except Exception as _exc:  # noqa: BLE001
    tianyi_client = None  # type: ignore[assignment]
    tianyi_cloud_upload = None  # type: ignore[assignment]
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

    def _redact_text(text: object) -> str:  # type: ignore[misc]
        return str(text or "")


_CLOUD_SAVE_ROOT_FOLDER = "freedeckCYCloudSaves"


def _folder_parts(raw: Any) -> List[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item or "").strip() for item in raw if str(item or "").strip()]
    text = str(raw or "").strip().strip("/")
    return [part for part in text.split("/") if part]


def _remote_folder_parts(raw: Any) -> List[str]:
    """把 --folder 规整成「相对 freedeckCYCloudSaves」的目录列表（容忍包含根目录）。

    CLI 默认 --folder=freedeckCYCloudSaves 表达的正是云存档根目录；实现层内部始终会
    再拼一次根目录，因此这里去掉开头一层，避免生成 /freedeckCYCloudSaves/freedeckCYCloudSaves。
    """
    parts = _folder_parts(raw)
    helper = getattr(tianyi_cloud_upload, "normalize_remote_folder_parts", None) if tianyi_cloud_upload else None
    if helper is not None:
        try:
            return list(helper(parts))
        except Exception:  # noqa: BLE001 - 兜底走本地去重逻辑
            pass
    if parts and parts[0].lower() == _CLOUD_SAVE_ROOT_FOLDER.lower():
        return parts[1:]
    return parts


def _folder_display_path(parts: Sequence[str]) -> str:
    """完整展示路径 /freedeckCYCloudSaves[/相对目录...]。"""
    suffix = "/".join(str(part) for part in parts)
    return f"/{_CLOUD_SAVE_ROOT_FOLDER}" + (f"/{suffix}" if suffix else "")


def _cookie_from_args(args: argparse.Namespace) -> str:
    if args.cookie_file:
        try:
            return Path(args.cookie_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"读取 cookie 文件失败: {exc}")
    return str(args.cookie or os.environ.get("FREEDECKCY_COOKIE", "") or "").strip()


# download url 里出现过的临时凭据参数（sk 是服务端签名，token/accessToken 为下载令牌）。
_REDACT_URL_QUERY_PATTERN = re.compile(
    r"(?i)([?&](?:sk|token|sign|signature|sessionkey|accesstoken|access_token|sig|auth|key)=)([^&#\s]*)"
)


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        # 天翼下载直链的 sk / token / accessToken 等查询参数属于临时凭据，必须一并脱敏。
        return _REDACT_URL_QUERY_PATTERN.sub(lambda match: f"{match.group(1)}<redacted>", _redact_text(value))
    if isinstance(value, list):
        return [_redact(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _redact(item) for key, item in value.items()}
    return value


def _print_result(payload: Any, *, as_json: bool) -> None:
    safe = _redact(payload)
    if as_json:
        print(json.dumps(safe, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(safe, ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="天翼云盘云存档纯 Python/Node 真机冒烟工具（不上传 cookie 到任何服务）"
    )
    parser.add_argument("action", choices=("check", "list", "upload", "download"))
    parser.add_argument("--cookie", default="", help="天翼 cookie；建议改用 FREEDECKCY_COOKIE 环境变量")
    parser.add_argument("--cookie-file", default="", help="从文件读取 cookie（文件权限请自行收紧）")
    parser.add_argument("--folder", default="freedeckCYCloudSaves", help="云端目录，默认 freedeckCYCloudSaves")
    parser.add_argument("--file", default="", help="upload: 本地文件路径")
    parser.add_argument("--file-id", default="", help="download: 云端 file_id")
    parser.add_argument("--output", default="", help="download: 本地输出路径")
    parser.add_argument(
        "--impl",
        choices=("auto", "python", "node"),
        default="",
        help="覆盖 FREEDECKCY_CLOUD_IMPL（默认读取环境变量，否则 auto）",
    )
    parser.add_argument("--json", action="store_true", help="以 JSON 输出（默认也是脱敏 JSON）")
    return parser


async def _list_folder(*, cookie: str, folder: Sequence[str]) -> Dict[str, Any]:
    """列目录：先走插件版本列表契约（只含 .7z），为空时再列出目录全部文件。

    版本列表契约与 Node 版 runListVersions 一致（只返回 .7z 存档）；但真机冒烟常用
    .bin / 任意小文件，若直接把契约结果当成「列目录结果」会把非 .7z 误判成列目录失败。
    因此当契约结果为空（目录存在时）再调用纯 Python 低层实现列出全部文件。
    """
    result = await tianyi_client.list_cloud_archives(
        cookie=cookie, remote_folder_parts=list(folder)
    )
    files_raw = result.get("files", [])
    archives = list(files_raw) if isinstance(files_raw, list) else []
    exists = bool(result.get("exists", True))
    listing: Dict[str, Any] = {
        "ok": True,
        "implementation": os.environ.get("FREEDECKCY_CLOUD_IMPL", "auto"),
        "cloud_path": _folder_display_path(folder),
        "exists": exists,
        "folder_id": str(result.get("folder_id", "") or ""),
        "folder": list(folder),
        "archives": archives,
        "files": archives,
    }
    if not exists:
        listing["reason"] = str(result.get("reason", "") or "folder_not_found")
        return listing
    if archives or tianyi_cloud_upload is None:
        return listing
    try:
        access_token = await tianyi_client.fetch_access_token(cookie)
        session_key = await tianyi_client.fetch_session_key(cookie, access_token)
        full = await tianyi_cloud_upload.list_cloud_files(
            cookie, access_token, list(folder), session_key
        )
    except Exception as exc:  # noqa: BLE001 - 补充诊断失败不应掩盖主结果
        listing["all_files_error"] = _redact_text(f"{type(exc).__name__}: {exc}")
        return listing
    listing["files"] = list(full.get("files") or [])
    listing["exists"] = bool(full.get("exists", listing["exists"]))
    listing["folder_id"] = str(full.get("folder_id") or listing.get("folder_id") or "")
    listing["trace"] = list(full.get("trace") or [])
    if not full.get("exists"):
        listing["reason"] = str(full.get("reason") or "folder_not_found")
    return listing


async def _run(args: argparse.Namespace) -> int:
    if args.impl:
        os.environ["FREEDECKCY_CLOUD_IMPL"] = args.impl
    if tianyi_client is None:
        print(f"缺少运行依赖（请先安装 requirements / 使用插件运行时）: {_IMPORT_ERROR}", file=sys.stderr)
        return 2
    cookie = _cookie_from_args(args)
    if not cookie:
        print("缺少 cookie：请设置 FREEDECKCY_COOKIE 或使用 --cookie-file", file=sys.stderr)
        return 2

    folder = _remote_folder_parts(args.folder)
    if args.action == "check":
        access_token = await tianyi_client.fetch_access_token(cookie)
        session_key = await tianyi_client.fetch_session_key(cookie, access_token)
        account = await tianyi_client.get_user_account(cookie)
        _print_result(
            {
                "ok": True,
                "implementation": os.environ.get("FREEDECKCY_CLOUD_IMPL", "auto"),
                "account": account or "",
                "access_token_present": bool(access_token),
                "session_key_present": bool(session_key),
            },
            as_json=args.json,
        )
        return 0

    if args.action == "list":
        _print_result(await _list_folder(cookie=cookie, folder=folder), as_json=args.json)
        return 0

    if args.action == "upload":
        local_path = str(args.file or "").strip()
        if not local_path:
            print("upload 需要 --file", file=sys.stderr)
            return 2
        result = await tianyi_client.upload_archive_to_cloud(
            cookie=cookie,
            local_file_path=local_path,
            remote_folder_parts=list(folder),
            remote_name="",
        )
        _print_result({"ok": True, "cloud_path": _folder_display_path(folder),
                       "folder": list(folder), "data": result}, as_json=args.json)
        return 0

    local_output = str(args.output or "").strip()
    if not args.file_id or not local_output:
        print("download 需要 --file-id 和 --output", file=sys.stderr)
        return 2
    result = await tianyi_client.download_cloud_archive(
        cookie=cookie,
        file_id=args.file_id,
        local_file_path=local_output,
    )
    _print_result({"ok": True, "data": result}, as_json=args.json)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return asyncio.run(_run(args))
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        print(_redact_text(f"冒烟失败: {type(exc).__name__}: {exc}"), file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
