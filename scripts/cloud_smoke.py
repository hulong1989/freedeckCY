#!/usr/bin/env python3
"""Tianyi Cloud smoke test for the pure-Python / Node implementations.

This is an interactive, opt-in tool: it never runs in CI and never prints the
cookie or access token. Use it after logging into cloud.189.cn to validate
upload/list/download on a real account.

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
    from service_common import _redact_text  # noqa: E402
    _IMPORT_ERROR = ""
except Exception as _exc:  # noqa: BLE001
    tianyi_client = None  # type: ignore[assignment]
    _IMPORT_ERROR = f"{type(_exc).__name__}: {_exc}"

    def _redact_text(text: object) -> str:  # type: ignore[misc]
        return str(text or "")


def _folder_parts(raw: Any) -> List[str]:
    if isinstance(raw, (list, tuple)):
        return [str(item or "").strip() for item in raw if str(item or "").strip()]
    text = str(raw or "").strip().strip("/")
    return [part for part in text.split("/") if part]


def _cookie_from_args(args: argparse.Namespace) -> str:
    if args.cookie_file:
        try:
            return Path(args.cookie_file).read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SystemExit(f"读取 cookie 文件失败: {exc}")
    return str(args.cookie or os.environ.get("FREEDECKCY_COOKIE", "") or "").strip()


def _redact(value: Any) -> Any:
    if isinstance(value, str):
        return _redact_text(value)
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

    folder = _folder_parts(args.folder)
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
        result = await tianyi_client.list_cloud_archives(cookie=cookie, remote_folder_parts=folder)
        _print_result({"ok": True, "files": result.get("files", []), "folder": folder}, as_json=args.json)
        return 0

    if args.action == "upload":
        local_path = str(args.file or "").strip()
        if not local_path:
            print("upload 需要 --file", file=sys.stderr)
            return 2
        result = await tianyi_client.upload_archive_to_cloud(
            cookie=cookie,
            local_file_path=local_path,
            remote_folder_parts=folder,
            remote_name="",
        )
        _print_result({"ok": True, "data": result}, as_json=args.json)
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
