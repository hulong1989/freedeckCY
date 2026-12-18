"""诊断 / 存储清理与选项 / 下载队列只读统计 / 模拟器健康。

从 tianyi_service.TianyiService 拆出的独立域（P0 渐进拆分，阶段 1C）：
- 诊断信息收集、自检、诊断包导出（diagnostics）
- 存储清理扫描/执行与存储位置选项（storage）
- 独立下载队列只读统计（download queue）
- 模拟器健康检查与修复计划（emulator health）
- 插件版本读取 _plugin_version（update 流程 / mod profile 反向依赖）

只依赖 self.store / self.plugin / self.catalog 与 service_common 的纯函数；
不反向导入 tianyi_service，也不 import 其它 *_flow 模块（跨域协作一律 self.xxx()）。
"""

from __future__ import annotations

import asyncio
import importlib
import io
import json
import os
import platform
import re
import shutil
import time
import zipfile
from dataclasses import asdict
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import aiohttp
import decky

import config
import download_queue
import emulator_health
import store_paths
from baidu_qr import request_qr
from emulator_manager import emulator_status, supported_platforms
from quark_client import check_quark_health
from xunlei_client import check_xunlei_health
from service_common import (
    _redact_text,
    _runtime_arch_name,
    _tail_text,
    _task_to_view,
    _write_private_file,
)
from steam_shortcuts import _find_steam_root, detect_proton_tool, is_droiddeck, list_all_shortcuts_sync
from storage_cleanup import clean_storage_cleanup as _clean_storage_cleanup
from storage_cleanup import scan_storage_cleanup as _scan_storage_cleanup
from storage_options import detect_storage_options
from tianyi_client import CLOUD_IMPL_ENV_VAR, build_tls_context, describe_tls_context, resolve_cloud_impl

# 纯 Python 云实现模块（P1.4 起为默认路径）；Node 版本仅作回退。
_CLOUD_PYTHON_MODULES: Tuple[str, ...] = (
    "cloud_crypto",
    "tianyi_cloud_upload",
    "tianyi_share_resolver",
)


def _probe_cloud_python_module(name: str) -> Tuple[bool, str]:
    """尝试导入单个纯 Python 云实现模块，返回 (ok, 错误摘要)；不抛出。"""
    try:
        importlib.import_module(name)
        return True, ""
    except Exception as exc:
        text = re.sub(r"\s+", " ", f"{type(exc).__name__}: {exc}").strip()
        return False, text[:80]


def _find_cloud_node_binary(root: str, arch: str) -> str:
    """只读解析云实现可用的 node：FREEDECKCY_NODE_BIN > 内置运行时 > 系统 PATH。

    优先级与 tianyi_client._resolve_node_binary 一致；自检保持只读（不 chmod、不写盘），
    因此内置 node 缺执行权限时这里按“不可用”处理，由 fix 提示重装/修复权限。
    找不到时返回空字符串。
    """
    candidates: List[str] = []
    env_path = str(os.getenv("FREEDECKCY_NODE_BIN") or "").strip()
    if env_path:
        candidates.append(env_path)
    if root:
        for parts in (
            ("runtime", "node", arch, "bin", "node"),
            ("node", arch, "bin", "node"),
            ("node", "bin", "node"),
        ):
            # defaults/ 优先；Store 构建会把 defaults/ 内容铺平到插件根，再回退 root/<rel>。
            candidates.extend(str(path) for path in store_paths.defaults_candidates(root, *parts))
    for candidate in candidates:
        try:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
        except Exception:
            continue
    try:
        return str(shutil.which("node") or "")
    except Exception:
        return ""


def _cloud_impl_check(
    impl: str, python_failures: Sequence[str], node_binary: str
) -> Tuple[str, str, str]:
    """生成云实现自检项：(status, detail, fix)。

    - auto：Python 优先，Python 模块不可用时回退 Node；缺 Node 只 warn，不影响默认路径。
    - python：从不使用 Node，缺 Node 只 warn（不 fail）。
    - node：需要 Node，缺 Node 为 fail 并给出安装/切换建议。
    """
    failures = list(python_failures or [])
    total = len(_CLOUD_PYTHON_MODULES)
    available = total - len(failures)
    modules_text = f"纯 Python 模块 {available}/{total} 可导入"
    # node 实现下 Python 模块不参与，只报数量，避免无关的导入错误占满 detail。
    if failures and impl != "node":
        modules_text += "（" + "；".join(failures) + "）"
    node_text = _redact_text(node_binary) if node_binary else "不可用"
    prefix = f"{CLOUD_IMPL_ENV_VAR}={impl}"

    if impl == "node":
        if node_binary:
            return "ok", f"{prefix}；使用 Node 实现（需要 Node）；{node_text}；{modules_text}（不参与）", ""
        return (
            "fail",
            f"{prefix}；需要 Node 运行时，但未找到可用 node（FREEDECKCY_NODE_BIN/内置运行时/PATH）；"
            f"{modules_text}（不参与）",
            "安装 node>=18 或设置 FREEDECKCY_NODE_BIN，或把 FREEDECKCY_CLOUD_IMPL 改为 auto/python",
        )

    if impl == "python":
        if failures:
            return (
                "fail",
                f"{prefix}；{modules_text}；该模式不使用 Node，云上传/分享解析不可用",
                "重新安装插件包以恢复 py_modules/cloud_*.py，或把 FREEDECKCY_CLOUD_IMPL 改为 auto/node",
            )
        if node_binary:
            return "ok", f"{prefix}；{modules_text}；不使用 Node（可用：{node_text}）", ""
        return "warn", f"{prefix}；{modules_text}；Node 不可用（该模式不使用，不影响）", ""

    # auto（未知值也按 auto 处理）：纯 Python 为默认路径，Node 只在 Python 不可用时回退。
    if not failures:
        if node_binary:
            return "ok", f"{prefix}；{modules_text}（默认路径）；Node 可用（可选）：{node_text}", ""
        return "warn", f"{prefix}；{modules_text}（默认路径）；Node 不可用（可选，不影响）", ""
    if node_binary:
        return (
            "warn",
            f"{prefix}；{modules_text}；回退 Node 实现：{node_text}",
            "重新安装插件包以恢复纯 Python 云实现（当前已回退 Node）",
        )
    return (
        "fail",
        f"{prefix}；{modules_text}；无可用 Node，云上传/分享解析不可用",
        "重新安装插件包，或安装 node/设置 FREEDECKCY_NODE_BIN",
    )


class DiagnosticsFlowMixin:
    """诊断 / 存储 / 下载队列 / 模拟器健康（阶段 1C）。"""

    def _plugin_version(self) -> str:
        """读取插件版本（package.json）。"""
        root = ""
        try:
            root = str(getattr(decky, "DECKY_PLUGIN_DIR", "") or "")
        except Exception:
            root = ""
        if not root:
            root = str(os.getenv("DECKY_PLUGIN_DIR", "") or "")
        path = os.path.join(root, "package.json") if root else ""
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return str(data.get("version") or "").strip()
        except Exception:
            return ""

    async def get_diagnostics(self) -> Dict[str, Any]:
        """收集诊断信息（日志与路径已脱敏，不含 cookie）。"""
        root = ""
        try:
            root = str(getattr(decky, "DECKY_PLUGIN_DIR", "") or "")
        except Exception:
            root = ""
        if not root:
            root = str(os.getenv("DECKY_PLUGIN_DIR", "") or "")

        arch = _runtime_arch_name()
        runtime: Dict[str, Dict[str, Any]] = {}
        for component, rel in (("aria2", "aria2c"), ("7z", "7zz"), ("node", os.path.join("bin", "node"))):
            path = str(store_paths.resolve_defaults_path(root, "runtime", component, arch, rel))
            exists = os.path.isfile(path)
            runtime[component] = {
                "path": _redact_text(path),
                "exists": exists,
                "size": os.path.getsize(path) if exists else 0,
            }

        log_file = str(getattr(config, "LOG_FILE", "") or config.DEFAULT_LOG_FILE)
        log_tail = _redact_text(await asyncio.to_thread(_tail_text, log_file, 300))
        recent_errors = [
            line for line in log_tail.splitlines() if re.search(r"ERROR|Exception|失败", line)
        ][-20:]

        task_counts: Dict[str, int] = {}
        for task in self.store.tasks:
            status = str(task.status or "unknown")
            task_counts[status] = task_counts.get(status, 0) + 1

        installed_bytes = sum(max(0, int(record.size_bytes or 0)) for record in self.store.installed_games)
        installed_missing = sum(
            1
            for record in self.store.installed_games
            if not os.path.isdir(str(record.install_path or ""))
        )

        steam_root = ""
        try:
            steam_root = await asyncio.to_thread(_find_steam_root)
        except Exception:
            steam_root = ""

        shortcut_titles: List[str] = []
        try:
            shortcut_info = await asyncio.to_thread(list_all_shortcuts_sync)
            shortcut_titles = [
                _redact_text(str(row.get("app_name", "") or ""))[:120]
                for row in list(shortcut_info.get("rows") or [])[:50]
                if str(row.get("app_name", "") or "").strip()
            ]
        except Exception:
            shortcut_titles = []

        settings: Dict[str, Any] = {}
        for key, value in asdict(self.store.settings).items():
            settings[key] = _redact_text(value) if isinstance(value, str) else value

        # 各网盘登录态只输出布尔值，绝不输出 Cookie/Token/Authorization。
        logins = {
            "tianyi": bool(str(self.store.login.cookie or "").strip()),
            "baidu_web": bool(self.store.baidu_login.logged_in),
            "baidu_openapi": bool(self.store.baidu_openapi.logged_in),
            "quark": bool(self.store.quark_login.logged_in),
            "xunlei": bool(self.store.xunlei_login.logged_in),
        }

        return {
            "generated_at": int(time.time()),
            "version": self._plugin_version(),
            "python": platform.python_version(),
            "system": platform.platform(),
            "arch": arch,
            "paths": {
                "plugin_dir": _redact_text(root),
                "state_file": _redact_text(self.store.state_file),
                "log_file": _redact_text(log_file),
                "steam_root": _redact_text(steam_root),
            },
            "runtime": runtime,
            "steam": {
                "root_exists": bool(steam_root and os.path.isdir(steam_root)),
                "proton_tool": detect_proton_tool(steam_root),
                "droiddeck": is_droiddeck(steam_root),
                "shortcut_titles": shortcut_titles,
            },
            "catalog": {
                "source": str(getattr(self.catalog, "source", "csv")),
                "json_path": _redact_text(str(getattr(self.catalog, "json_path", "") or "")),
                "total": len(self.catalog.entries),
                "platforms": self.catalog.platform_counts(),
                "cover_index_total": self.catalog.cover_index_total,
                "with_cover": sum(
                    1 for entry in self.catalog.entries if entry.cover_url or entry.cover_portrait_url
                ),
            },
            "tasks": {
                "counts": task_counts,
                "total": len(self.store.tasks),
                "recent": [
                    {
                        key: (_redact_text(value) if isinstance(value, str) else value)
                        for key, value in _task_to_view(task).items()
                    }
                    for task in sorted(
                        self.store.tasks,
                        key=lambda item: int(getattr(item, "updated_at", 0) or 0),
                        reverse=True,
                    )[:10]
                ],
            },
            "installed": {
                "total": len(self.store.installed_games),
                "bytes": installed_bytes,
                "missing_paths": installed_missing,
            },
            "settings": settings,
            "logins": logins,
            "emulators": {
                name: emulator_status(name, root) for name in supported_platforms()
            },
            "recent_errors": recent_errors,
            "log_tail": log_tail,
        }

    def _node_runtime_optional(self) -> bool:
        """Node is optional once the pure-Python cloud implementation is active."""
        try:
            return resolve_cloud_impl() != "node"
        except Exception:
            return False

    async def _runtime_version_check(self, path: str, args: Sequence[str]) -> Tuple[bool, str]:
        """运行运行时 --version，返回 (ok, 摘要)。"""
        if not path or not os.path.isfile(path):
            return False, "文件不存在"
        if not os.access(path, os.X_OK):
            return False, "没有执行权限"
        try:
            proc = await asyncio.create_subprocess_exec(
                path,
                *args,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
            except asyncio.TimeoutError:
                proc.kill()
                await proc.wait()
                return False, "执行超时"
            text = (stdout or b"").decode("utf-8", "replace").strip().splitlines()
            return proc.returncode == 0, (text[0][:160] if text else f"exit={proc.returncode}")
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"[:200]

    async def run_diagnostics(self, include_network: bool = True) -> Dict[str, Any]:
        """运行可用性自检，供 QAM/诊断包定位问题（不输出 cookie/token）。"""
        checks: List[Dict[str, str]] = []

        def add(check_id: str, label: str, status: str, detail: str, fix: str = "") -> None:
            checks.append(
                {
                    "id": check_id,
                    "label": label,
                    "status": status,
                    "detail": _redact_text(detail)[:500],
                    "fix": fix[:300],
                }
            )

        root = ""
        try:
            root = str(getattr(decky, "DECKY_PLUGIN_DIR", "") or "")
        except Exception:
            root = ""
        if not root:
            root = str(os.getenv("DECKY_PLUGIN_DIR", "") or "")
        arch = _runtime_arch_name()

        # 插件版本/目录
        version = self._plugin_version()
        add("plugin", "插件版本", "ok" if version else "warn", f"v{version or '未知'}；{root or '未获取插件目录'}", "确认已通过 Decky 安装并重启插件")

        # 状态目录可写
        state_dir = os.path.dirname(os.path.abspath(self.store.state_file))
        try:
            os.makedirs(state_dir, exist_ok=True)
            probe = os.path.join(state_dir, ".diag-write-test")
            with open(probe, "w", encoding="utf-8") as fh:
                fh.write("ok")
            os.remove(probe)
            mode = oct(os.stat(self.store.state_file).st_mode & 0o777) if os.path.isfile(self.store.state_file) else "未创建"
            add("state_dir", "状态目录", "ok", f"{_redact_text(state_dir)} 可写；state={mode}", "检查 ~/.local/share/freedeckCY 权限")
        except Exception as exc:
            add("state_dir", "状态目录", "fail", f"{_redact_text(state_dir)} 不可写：{exc}", "修复目录权限或磁盘空间")

        # 下载/安装目录
        for key, label in (("download_dir", "下载目录"), ("install_dir", "安装目录")):
            value = str(getattr(self.store.settings, key, "") or "").strip()
            if not value:
                add(key, label, "warn", "未设置", "在设置 → 路径里选择目录")
                continue
            path = os.path.realpath(os.path.expanduser(value))
            try:
                os.makedirs(path, exist_ok=True)
                usage = shutil.disk_usage(path)
                free_gb = usage.free / (1024 ** 3)
                status = "ok"
                detail = f"{_redact_text(path)}；剩余 {free_gb:.1f} GB"
                fix = ""
                if not os.access(path, os.W_OK):
                    status, detail, fix = "fail", f"{_redact_text(path)} 不可写", "重新选择目录/修复权限"
                elif free_gb < 2:
                    status, detail, fix = "warn", f"{_redact_text(path)} 剩余仅 {free_gb:.2f} GB", "清理空间或换 SD 卡"
                add(key, label, status, detail, fix)
            except Exception as exc:
                add(key, label, "fail", f"{_redact_text(path)} 不可用：{exc}", "重新选择目录")

        # 运行时
        for component, rel, args in (
            ("aria2", "aria2c", ("--version",)),
            ("7z", "7zz", ("i",)),
            ("node", os.path.join("bin", "node"), ("--version",)),
        ):
            path = str(store_paths.resolve_defaults_path(root, "runtime", component, arch, rel))
            ok, detail = await self._runtime_version_check(path, list(args))
            optional_node = component == "node" and not ok and self._node_runtime_optional()
            detail_text = f"{detail}；{_redact_text(path)}"
            if optional_node:
                detail_text += "（可选：纯 Python 云实现已启用）"
            add(
                f"runtime_{component}",
                f"运行时 {component}",
                "ok" if ok else ("warn" if optional_node else "fail"),
                detail_text,
                "重新安装插件包，或执行 make runtime 后重打包",
            )

        # 云实现（FREEDECKCY_CLOUD_IMPL：纯 Python 优先，Node 回退）
        try:
            cloud_impl = str(resolve_cloud_impl() or "auto")
        except Exception:
            cloud_impl = "auto"
        cloud_python_failures: List[str] = []
        for module_name in _CLOUD_PYTHON_MODULES:
            module_ok, module_error = _probe_cloud_python_module(module_name)
            if not module_ok:
                cloud_python_failures.append(f"{module_name}: {module_error}")
        cloud_status, cloud_detail, cloud_fix = _cloud_impl_check(
            cloud_impl, cloud_python_failures, _find_cloud_node_binary(root, arch)
        )
        add("cloud_impl", "云实现", cloud_status, cloud_detail, cloud_fix)

        # 目录
        try:
            total = len(self.catalog.entries)
            add(
                "catalog",
                "游戏目录",
                "ok" if total > 0 else "fail",
                f"{total} 条，平台 {len(self.catalog.platform_counts())} 个，封面 {self.catalog.cover_index_total} 个",
                "检查 defaults/tianyi_catalog 是否存在",
            )
        except Exception as exc:
            add("catalog", "游戏目录", "fail", f"读取失败：{exc}", "重新安装插件包")

        # Steam
        try:
            steam_root = await asyncio.to_thread(_find_steam_root)
            if not steam_root:
                add("steam", "Steam 目录", "fail", "未找到 Steam 安装目录", "确认 Steam 已安装/路径可访问")
            else:
                shortcut_info = await asyncio.to_thread(list_all_shortcuts_sync)
                rows = shortcut_info.get("rows") if isinstance(shortcut_info, dict) else []
                count = len(rows or [])
                if shortcut_info.get("ok"):
                    titles = [
                        str(row.get("app_name", "") or "").strip()
                        for row in list(rows or [])[:5]
                        if str(row.get("app_name", "") or "").strip()
                    ]
                    title_text = f"（{'、'.join(_redact_text(title) for title in titles)}）" if titles else ""
                    add(
                        "steam",
                        "Steam 快捷方式",
                        "ok",
                        f"{_redact_text(steam_root)}；{count} 个快捷方式{title_text}",
                        "",
                    )
                else:
                    add(
                        "steam",
                        "Steam 快捷方式",
                        "warn",
                        f"{_redact_text(steam_root)}；{shortcut_info.get('message', '读取失败')}",
                        "确认 Steam 已登录且 userdata 可读",
                    )
        except Exception as exc:
            add("steam", "Steam 快捷方式", "warn", f"检查失败：{exc}", "查看日志 shortcuts 相关错误")

        # 存储挂载
        try:
            storage = await asyncio.to_thread(detect_storage_options, home=os.path.expanduser("~"))
            external = storage.get("external") or []
            labels = "，".join(str(item.get("label", "")) for item in external[:5]) or "无"
            add("storage", "SD/外置存储", "ok", f"检测到 {len(external)} 个：{labels}", "如未挂载，先在 SteamOS 挂载 SD 卡")
        except Exception as exc:
            add("storage", "SD/外置存储", "warn", f"检测失败：{exc}", "")

        # 网络 / 百度二维码
        if include_network:
            try:
                tls_info = describe_tls_context()
                tls_ok = int(tls_info.get("ca_count", 0) or 0) >= 50 and not bool(tls_info.get("insecure"))
                add(
                    "tls_ca",
                    "TLS CA 证书",
                    "ok" if tls_ok else "warn",
                    f"CA={_redact_text(str(tls_info.get('selected_ca_file', '')))}；"
                    f"{int(tls_info.get('ca_count', 0) or 0)} 个证书；校验={tls_info.get('verify_mode', '')}",
                    "内置 cacert.pem 缺失或校验被关闭；重新安装插件包",
                )
            except Exception as exc:
                add("tls_ca", "TLS CA 证书", "warn", f"{type(exc).__name__}: {exc}", "检查插件 py_modules/cacert.pem")

            try:
                timeout = aiohttp.ClientTimeout(total=8, connect=5)
                connector = aiohttp.TCPConnector(ssl=build_tls_context())
                async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                    async with session.get("https://uop.quark.cn/") as response:
                        add(
                            "network_quark",
                            "夸克扫码网络",
                            "ok" if int(response.status) < 500 else "warn",
                            f"HTTP {int(response.status)}",
                            "检查网络/DNS/代理；如证书链失败，确认插件内置 cacert.pem 存在",
                        )
            except Exception as exc:
                add(
                    "network_quark",
                    "夸克扫码网络",
                    "fail",
                    f"{type(exc).__name__}: {exc}",
                    "检查 uop.quark.cn 连通性与内置 CA 证书",
                )

            try:
                timeout = aiohttp.ClientTimeout(total=8, connect=5)
                connector = aiohttp.TCPConnector(ssl=build_tls_context())
                async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                    async with session.get("https://cloud.189.cn/") as response:
                        add(
                            "network_tianyi",
                            "天翼云网络",
                            "ok" if int(response.status) < 500 else "warn",
                            f"HTTP {int(response.status)}",
                            "检查网络/DNS/代理",
                        )
            except Exception as exc:
                add(
                    "network_tianyi",
                    "天翼云网络",
                    "warn",
                    f"{type(exc).__name__}: {exc}",
                    "检查网络/DNS/代理；如证书链失败，设置 SSL_CERT_FILE 或 FREEDECKCY_TLS_CA_FILE 指向系统 CA",
                )

            try:
                qr = await asyncio.wait_for(request_qr(), timeout=12)
                add("baidu_qr", "百度扫码接口", "ok", f"getqrcode 正常（sign 长度 {len(qr.get('sign', ''))}）", "")
            except Exception as exc:
                add(
                    "baidu_qr",
                    "百度扫码接口",
                    "fail",
                    f"{type(exc).__name__}: {exc}",
                    "检查 passport.baidu.com 连通性/证书；v0.19.2+ 已内置 TLS 回退",
                )

            quark_cookie = str(self.store.quark_login.cookie or "").strip()
            if quark_cookie:
                try:
                    quark_health = await check_quark_health(quark_cookie)
                except Exception as exc:  # check_quark_health 对调用方不抛异常，兜底防御
                    quark_health = {"ok": False, "stage": "error", "error": f"{type(exc).__name__}: {exc}"}
                quark_ok = bool(quark_health.get("ok"))
                quark_user = str(quark_health.get("user") or "").strip()
                quark_detail = (
                    f"账号 {quark_user}；{quark_health.get('message', '')}"
                    if quark_user
                    else str(quark_health.get("message") or quark_health.get("error") or "")
                )
                add(
                    "quark_login",
                    "夸克网盘登录",
                    "ok" if quark_ok else "warn",
                    quark_detail,
                    "在设置 → 夸克网盘重新粘贴 Cookie" if not quark_ok else "",
                )
            else:
                add("quark_login", "夸克网盘登录", "skip", "未配置夸克 Cookie", "使用夸克源安装时在设置中粘贴 Cookie")

            xunlei_authorization = str(self.store.xunlei_login.authorization or "").strip()
            xunlei_cookie = str(self.store.xunlei_login.cookie or "").strip()
            if xunlei_authorization or xunlei_cookie:
                try:
                    xunlei_health = await check_xunlei_health(xunlei_authorization, xunlei_cookie)
                except Exception as exc:  # check_xunlei_health 对调用方不抛异常，兜底防御
                    xunlei_health = {"ok": False, "stage": "error", "error": f"{type(exc).__name__}: {exc}"}
                xunlei_ok = bool(xunlei_health.get("ok"))
                xunlei_user = str(xunlei_health.get("user") or "").strip()
                xunlei_detail = (
                    f"账号 {xunlei_user}；{xunlei_health.get('message', '')}"
                    if xunlei_user
                    else str(xunlei_health.get("message") or xunlei_health.get("error") or "")
                )
                add(
                    "xunlei_login",
                    "迅雷网盘登录",
                    "ok" if xunlei_ok else "warn",
                    xunlei_detail,
                    "在设置 → 迅雷网盘重新粘贴 Authorization/Cookie" if not xunlei_ok else "",
                )
            else:
                add(
                    "xunlei_login",
                    "迅雷网盘登录",
                    "skip",
                    "未配置迅雷 Authorization/Cookie（公开分享可不登录解析）",
                    "使用需要登录的迅雷分享时，在设置中粘贴 Authorization/Cookie",
                )
        else:
            add("baidu_qr", "百度扫码接口", "skip", "未执行网络检查", "")
            add("quark_login", "夸克网盘登录", "skip", "未执行网络检查", "")
            add("xunlei_login", "迅雷网盘登录", "skip", "未执行网络检查", "")

        # 任务/已安装
        failed_tasks = sum(1 for task in self.store.tasks if str(getattr(task, "status", "")).lower() in {"failed", "error"})
        failed_installs = [
            task for task in self.store.tasks
            if str(getattr(task, "status", "") or "") == "complete"
            and str(getattr(task, "install_status", "") or "") == "failed"
        ]
        pending_installs = [
            task for task in self.store.tasks
            if str(getattr(task, "status", "") or "") == "complete"
            and not bool(getattr(task, "post_processed", False))
        ]
        task_status = "warn" if (failed_tasks or failed_installs or pending_installs) else "ok"
        task_detail = (
            f"{len(self.store.tasks)} 个任务（失败 {failed_tasks}，"
            f"安装失败 {len(failed_installs)}，待安装 {len(pending_installs)}），"
            f"{len(self.store.installed_games)} 个已安装"
        )
        if failed_installs:
            task_detail += "；" + "；".join(
                _redact_text(str(getattr(task, "install_message", "") or ""))[:160]
                for task in failed_installs[:2]
            )
        add(
            "tasks",
            "任务与已安装",
            task_status,
            task_detail,
            "查看主页任务安装失败原因/日志" if task_status == "warn" else "",
        )

        # 日志
        try:
            log_file = str(getattr(config, "LOG_FILE", "") or config.DEFAULT_LOG_FILE)
            log_tail = await asyncio.to_thread(_tail_text, log_file, 300)
            error_lines = [line for line in log_tail.splitlines() if re.search(r"ERROR|Exception|失败", line)]
            add(
                "log",
                "日志",
                "warn" if error_lines else "ok",
                f"最近错误行 {len(error_lines)} 条；{_redact_text(log_file)}",
                "导出诊断包查看 log-tail.txt" if error_lines else "",
            )
        except Exception as exc:
            add("log", "日志", "warn", f"读取失败：{exc}", "")

        summary = {"ok": 0, "warn": 0, "fail": 0, "skip": 0}
        for check in checks:
            status = str(check.get("status", "") or "warn")
            summary[status] = summary.get(status, 0) + 1
        return {
            "generated_at": int(time.time()),
            "version": version,
            "arch": arch,
            "summary": summary,
            "checks": checks,
        }

    async def export_diagnostics(self) -> bytes:
        """导出诊断 zip（diagnostics.json + log-tail.txt + README）。"""
        diagnostics = await self.get_diagnostics()
        self_check = await self.run_diagnostics(include_network=True)
        log_tail = str(diagnostics.pop("log_tail", "") or "")
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr(
                "diagnostics.json",
                json.dumps(diagnostics, ensure_ascii=False, indent=2),
            )
            archive.writestr("self-check.json", json.dumps(self_check, ensure_ascii=False, indent=2))
            archive.writestr("log-tail.txt", log_tail)
            archive.writestr(
                "README.txt",
                "FreedeckCY 诊断包\n\n"
                "diagnostics.json：版本/路径/运行时/任务/已安装统计（cookie 与 token 已脱敏，HOME 替换为 ~）\n"
                "self-check.json：自检结果（插件/目录/运行时/云实现/Steam/存储/网络/百度扫码/任务/日志）\n"
                f"log-tail.txt：{diagnostics.get('paths', {}).get('log_file', '')} 末尾 300 行（同样脱敏）\n\n"
                "提交 issue 时请附上本 zip；如需进一步排查，可在 Deck 桌面终端运行 make doctor。\n",
            )
        return buffer.getvalue()

    async def export_diagnostics_to_downloads(self) -> Dict[str, Any]:
        """把诊断包写到下载目录，供 QAM 一键导出。"""
        data = await self.export_diagnostics()
        target_dir = str(self.store.settings.download_dir or "").strip()
        if not target_dir:
            target_dir = str(getattr(self.plugin, "downloads_dir", "") or "").strip()
        if not target_dir:
            target_dir = os.path.expanduser("~/Downloads")
        target_dir = os.path.realpath(os.path.expanduser(target_dir))
        await asyncio.to_thread(os.makedirs, target_dir, exist_ok=True)
        filename = f"freedeckcy-diagnostics-{time.strftime('%Y%m%d-%H%M%S')}.zip"
        path = os.path.join(target_dir, filename)
        await asyncio.to_thread(_write_private_file, path, data)
        return {
            "path": _redact_text(path),
            "filename": filename,
            "size": len(data),
            "message": f"诊断包已导出：{_redact_text(path)}",
        }

    def _storage_cleanup_paths(self) -> Dict[str, str]:
        """清理扫描使用的固定根目录。"""
        settings = self.store.settings
        download_dir = str(settings.download_dir or self.plugin.downloads_dir or os.path.expanduser("~/Downloads"))
        install_dir = str(settings.install_dir or os.path.expanduser("~/Games/freedeckCY"))
        return {
            "download_dir": os.path.realpath(os.path.expanduser(download_dir)),
            "install_dir": os.path.realpath(os.path.expanduser(install_dir)),
            "update_dir": os.path.realpath(os.path.expanduser("~/Downloads")),
            "backup_dir": os.path.realpath(os.path.join(config.DECKY_SEND_DIR, "backups", "legacy")),
        }

    async def scan_storage_cleanup(self) -> Dict[str, Any]:
        """扫描更新包/隔离文件/历史备份，返回可清理项。"""
        paths = self._storage_cleanup_paths()
        return await asyncio.to_thread(_scan_storage_cleanup, **paths)

    async def clean_storage_cleanup(self, categories: Sequence[str]) -> Dict[str, Any]:
        """只清理扫描结果中标记为 safe 的类别。"""
        selected = [str(item or "").strip() for item in categories or []]
        selected = [item for item in selected if item]
        if not selected:
            return {"ok": False, "message": "未选择要清理的类别", "deleted_files": 0, "freed_bytes": 0, "errors": []}
        paths = self._storage_cleanup_paths()
        result = await asyncio.to_thread(_clean_storage_cleanup, categories=selected, **paths)
        if result.get("deleted_files"):
            config.logger.info(
                "存储清理: 删除 %s 个文件，释放 %s 字节",
                result.get("deleted_files"),
                result.get("freed_bytes"),
            )
        return result

    async def get_storage_options(self) -> Dict[str, Any]:
        """返回内置存储与可写 SD/外置挂载，供下载/安装目录一键选择。"""
        data = await asyncio.to_thread(detect_storage_options, home=os.path.expanduser("~"))
        data["download_dir"] = str(self.store.settings.download_dir or "")
        data["install_dir"] = str(self.store.settings.install_dir or "")
        return data

    def _empty_download_queue_stats(self, state_path: str) -> Dict[str, Any]:
        by_status = {status: 0 for status in download_queue.ALL_STATUSES}
        return {
            "total": 0,
            "unfinished": 0,
            "running": 0,
            "ready": 0,
            "available_slots": download_queue.DEFAULT_CONCURRENCY,
            "by_status": by_status,
            "max_concurrency": download_queue.DEFAULT_CONCURRENCY,
            "max_queue_size": download_queue.DEFAULT_MAX_QUEUE_SIZE,
            "max_complete_history": download_queue.DEFAULT_MAX_COMPLETE_HISTORY,
            "state_path": state_path,
        }

    def _read_download_queue_snapshot(
        self, *, status: Any = None, include_complete: Any = True
    ) -> Dict[str, Any]:
        """读取独立下载队列的状态快照（只读；不改变现有下载流程）。"""
        state_path = self._download_queue_state_path()
        result: Dict[str, Any] = {
            "available": False,
            "state_path": state_path,
            "stats": self._empty_download_queue_stats(state_path),
            "items": [],
            "total": 0,
            "corrupt_backup": "",
            "message": "",
        }
        if not os.path.isfile(state_path):
            result["message"] = "下载队列状态文件不存在（当前下载仍由插件现有流程执行）"
            return result
        status_filter = status
        if isinstance(status_filter, str):
            status_filter = status_filter.strip() or None
        try:
            queue = download_queue.DownloadQueue(state_path)
            result["stats"] = queue.stats()
            corrupt_backup = str(getattr(queue, "last_corrupt_backup", "") or "")
            items = queue.list(
                status=status_filter,
                include_complete=self._feature_bool(include_complete, True),
            )
        except Exception as exc:
            result["message"] = f"读取下载队列失败：{exc}"
            return result
        result["available"] = True
        result["corrupt_backup"] = corrupt_backup
        result["items"] = items
        result["total"] = len(items)
        result["message"] = (
            f"下载队列文件损坏，已按空队列处理（备份：{os.path.basename(corrupt_backup)}）"
            if corrupt_backup
            else "下载队列只读接入，未替换现有 aria2 下载流程"
        )
        return result

    async def get_download_queue_stats(
        self, status: Any = None, include_complete: Any = True
    ) -> Dict[str, Any]:
        """下载队列统计 + 任务列表（供 UI 展示）。"""
        return await asyncio.to_thread(
            self._read_download_queue_snapshot,
            status=status,
            include_complete=include_complete,
        )

    async def list_download_queue(
        self, status: Any = None, include_complete: Any = True
    ) -> Dict[str, Any]:
        """下载队列任务列表（只读）。"""
        return await self.get_download_queue_stats(
            status=status, include_complete=include_complete
        )

    async def get_emulator_health(self, platforms: Any = None) -> Dict[str, Any]:
        """检查模拟器安装/BIOS/固件/keys/存档目录健康状态（只读探测）。"""
        try:
            report = await asyncio.to_thread(emulator_health.check_all, platforms)
        except ValueError as exc:
            raise ValueError(f"模拟器平台参数非法：{exc}") from exc
        except Exception as exc:
            config.logger.warning("模拟器健康检查失败: %s", exc)
            return {
                "ok": False,
                "items": [],
                "totals": {
                    "total": 0,
                    "ok": 0,
                    "needs_repair": 0,
                    "installed": 0,
                    "missing": 0,
                    "issues": 0,
                    "errors": 0,
                    "warnings": 0,
                    "infos": 0,
                },
                "error": str(exc),
                "message": f"模拟器健康检查失败：{exc}",
            }
        result = dict(report) if isinstance(report, Mapping) else {"ok": False, "items": [], "totals": {}}
        result.setdefault("message", "模拟器环境体检完成（只读探测，不会下载或写入）")
        return result

    async def get_emulator_repair_plan(self, platform: Any = None) -> Dict[str, Any]:
        """根据健康报告生成模拟器修复计划（只描述动作，不执行）。"""
        platforms = None
        platform_key = str(platform or "").strip()
        if platform_key:
            platforms = [platform_key]
        try:
            report = await asyncio.to_thread(emulator_health.check_all, platforms)
            if platform_key:
                items = list(report.get("items") or []) if isinstance(report, Mapping) else []
                if not items:
                    raise ValueError(f"未找到平台 {platform_key} 的体检报告")
                plan = await asyncio.to_thread(emulator_health.build_repair_plan, items[0])
            else:
                plan = await asyncio.to_thread(emulator_health.build_repair_plan, report)
        except ValueError as exc:
            raise ValueError(f"模拟器平台参数非法：{exc}") from exc
        except Exception as exc:
            config.logger.warning("生成模拟器修复计划失败: %s", exc)
            return {
                "safe": True,
                "ok": False,
                "actions": [],
                "manual_steps": [],
                "items": [],
                "requires_user_files": False,
                "error": str(exc),
                "message": f"生成模拟器修复计划失败：{exc}",
            }
        result = dict(plan) if isinstance(plan, Mapping) else {"safe": True, "ok": False, "actions": []}
        result["platforms"] = [platform_key] if platform_key else list(emulator_health.SUPPORTED_PLATFORMS)
        result.setdefault("message", "修复计划已生成（仅描述动作，不会自动执行）")
        return result
