"""插件更新检查与下载流程。

从 tianyi_service.TianyiService 拆出的第一块（P0 渐进拆分）：
- 自有服务器签名清单
- GitHub Release 回退
- 更新包下载与 SHA256 校验

只依赖 self.plugin / self.store / self._update_cache，不反向导入 tianyi_service。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import platform
import re
import ssl
import tempfile
import time
from typing import Any, Dict, Optional
from urllib.parse import urljoin, urlparse

import aiohttp

import catalog_signature
import config
from tianyi_client import build_tls_context


logger = logging.getLogger("freedeckcy")

# 默认绝不因证书错误自动降级；只有显式设置该环境变量才允许跳过校验（排障用）。
INSECURE_TLS_ENV = "FREEDECKCY_UPDATE_INSECURE_TLS"
_TRUTHY_VALUES = {"1", "true", "yes", "on"}


WIN_CLIENT_TAG_PREFIXES = ("win-", "win_", "winclient-", "desktop-")


def update_insecure_tls_enabled() -> bool:
    """是否显式允许 GitHub 更新检查/下载跳过 TLS 证书校验。"""
    raw = str(os.environ.get(INSECURE_TLS_ENV, "") or "").strip().lower()
    return raw in _TRUTHY_VALUES


def _warn_update_insecure_tls(where: str) -> None:
    logger.warning(
        "%s=1 已启用：%s 将跳过 TLS 证书校验（仅限排障，存在中间人风险；"
        "SHA256 仅能校验完整性，不能证明来源可信）",
        INSECURE_TLS_ENV,
        where,
    )


def _is_tls_cert_error(exc: BaseException) -> bool:
    """识别证书链/校验失败（含 aiohttp 包装异常与 __cause__ 链）。"""
    if isinstance(exc, ssl.SSLCertVerificationError):
        return True
    text = str(exc or "").upper()
    if "CERTIFICATE" in text or "CERTIFICATE_VERIFY_FAILED" in text:
        return True
    for attr in ("__cause__", "__context__"):
        nested = getattr(exc, attr, None)
        if isinstance(nested, BaseException) and nested is not exc and _is_tls_cert_error(nested):
            return True
    return False


def _is_windows_client_tag(tag: str) -> bool:
    """Return True for GitHub releases that belong to the Windows client, not the plugin."""
    normalized = str(tag or "").strip().lower()
    if not normalized:
        return False
    return any(normalized.startswith(prefix) for prefix in WIN_CLIENT_TAG_PREFIXES)


def _select_plugin_release(releases):
    """Pick the newest non-draft, non-prerelease plugin release and skip Windows-client releases."""
    if not isinstance(releases, list):
        return None
    for item in releases:
        if not isinstance(item, dict):
            continue
        if item.get("draft") or item.get("prerelease"):
            continue
        tag = str(item.get("tag_name") or "").strip()
        if not tag or _is_windows_client_tag(tag):
            continue
        return item
    return None


def _parse_version(value: str):
    """把 1.2.3 / 1.2.3-beta 解析成可比较元组。"""
    parts = []
    for token in re.split(r"[.\-+]", str(value or "").strip().lstrip("vV")):
        match = re.match(r"\d+", token)
        if match:
            parts.append(int(match.group(0)))
    return tuple(parts)


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _redact_update_path(value: str) -> str:
    text = str(value or "")
    home = os.path.expanduser("~")
    if home and text.startswith(home):
        return "~" + text[len(home):]
    return text


def _default_update_download_dir() -> str:
    """插件更新包固定写本机内置硬盘 ~/Downloads，不跟随 SD 卡下载目录。"""
    return os.path.join(os.path.expanduser("~"), "Downloads")


def _describe_exception(exc: BaseException) -> str:
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class UpdateFlowMixin:
    """更新检查/下载；由 TianyiService 继承。"""

    async def _check_server_update(self, current: str) -> Optional[Dict[str, Any]]:
        """从自有目录服务器读取并验签插件更新清单。"""
        catalog_url = str(getattr(self.store.settings, "catalog_url", "") or "").strip()
        if not catalog_url:
            catalog_url = str(getattr(config, "DEFAULT_CATALOG_CSV_URL", "") or "").strip()
        parsed = urlparse(catalog_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return None
        base = f"{parsed.scheme}://{parsed.netloc}"
        latest_url = base + "/api/update/latest"
        headers = {"Accept": "application/json", "User-Agent": "freedeckCY"}
        try:
            timeout = aiohttp.ClientTimeout(total=12)
            connector = aiohttp.TCPConnector(ssl=build_tls_context())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector, headers=headers) as session:
                async with session.get(latest_url) as response:
                    if int(response.status) != 200:
                        return None
                    raw = await response.read()
                async with session.get(latest_url + ".json.sig") as response:
                    if int(response.status) != 200:
                        return None
                    signature = (await response.text()).strip()
        except Exception as exc:
            logger.info("自有服务器更新检查不可用: %s", _describe_exception(exc))
            return None
        if not catalog_signature.verify_signature(raw, signature):
            logger.warning("自有服务器更新清单签名无效")
            return None
        try:
            manifest = json.loads(raw.decode("utf-8"))
        except Exception:
            return None
        if not isinstance(manifest, dict):
            return None
        latest = str(manifest.get("version", "") or "").strip().lstrip("vV")
        if not latest:
            return None
        assets = []
        for item in list(manifest.get("assets") or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name", "") or "").strip()
            url = str(item.get("url", "") or "").strip()
            sha256 = str(item.get("sha256", "") or "").strip().lower()
            if not name or not url or not sha256:
                continue
            absolute_url = urljoin(base + "/", url)
            assets.append({
                "name": name,
                "url": absolute_url,
                "size": max(0, _safe_int(item.get("size"), 0)),
                "digest": f"sha256:{sha256}",
                "arch": str(item.get("arch", "") or "").strip(),
            })
        return {
            "ok": True,
            "source": "server",
            "current": current,
            "latest": latest,
            "has_update": _parse_version(latest) > _parse_version(current),
            "url": latest_url,
            "name": str(manifest.get("notes", "") or ""),
            "published_at": str(manifest.get("published_at", "") or ""),
            "assets": assets,
        }

    async def _check_github_update(self, current: str) -> Dict[str, Any]:
        """从 GitHub Releases 读取最新插件版本。"""
        api_url = "https://api.github.com/repos/hulong1989/freedeckCY/releases?per_page=30"
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "freedeckCY",
        }
        payload = None
        tls_insecure = False
        last_error = ""
        cert_failed = False
        attempts = [False]
        if update_insecure_tls_enabled():
            attempts.append(True)
        for insecure in attempts:
            if insecure:
                _warn_update_insecure_tls("GitHub 更新检查")
            try:
                timeout = aiohttp.ClientTimeout(total=10)
                connector = aiohttp.TCPConnector(ssl=False if insecure else build_tls_context())
                async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                    async with session.get(api_url, headers=headers) as response:
                        if int(response.status) != 200:
                            return {
                                "ok": False,
                                "current": current,
                                "message": f"GitHub API HTTP {int(response.status)}",
                                "tls_insecure": bool(insecure),
                            }
                        data = await response.json(content_type=None)
                        selected = _select_plugin_release(data)
                        if selected is None:
                            return {
                                "ok": False,
                                "current": current,
                                "message": "GitHub 上没有找到插件版本（已跳过 Windows 客户端发布）",
                                "tls_insecure": bool(insecure),
                            }
                        payload = selected
                        tls_insecure = insecure
                        break
            except Exception as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                # 证书链失败时，只有显式环境开关才允许降级重试一次；默认直接失败，
                # 由 check_update 保留自有服务器（签名清单）结果作为回退。
                if not insecure and _is_tls_cert_error(exc) and update_insecure_tls_enabled():
                    continue
                cert_failed = _is_tls_cert_error(exc)
                break
        if payload is None:
            self._update_tls_insecure = False
            message = f"检查更新失败: {last_error}"
            if cert_failed and not update_insecure_tls_enabled():
                message += (
                    f"（TLS 证书校验失败；如确需排障可显式设置 {INSECURE_TLS_ENV}=1，"
                    "但不会自动关闭校验）"
                )
            return {
                "ok": False,
                "current": current,
                "message": message,
                "tls_insecure": bool(tls_insecure),
            }
        self._update_tls_insecure = bool(tls_insecure)
        latest = str(payload.get("tag_name") or "").strip().lstrip("vV")
        assets = []
        for item in list(payload.get("assets") or []):
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            url = str(item.get("browser_download_url") or "").strip()
            if not name or not url:
                continue
            assets.append({
                "name": name,
                "url": url,
                "size": max(0, _safe_int(item.get("size"), 0)),
                "digest": str(item.get("digest") or "").strip(),
            })
        return {
            "ok": True,
            "current": current,
            "latest": latest,
            "has_update": _parse_version(latest) > _parse_version(current),
            "url": str(payload.get("html_url") or ""),
            "name": str(payload.get("name") or ""),
            "published_at": str(payload.get("published_at") or ""),
            "assets": assets,
            "tls_insecure": bool(tls_insecure),
        }

    async def check_update(self, force: bool = False) -> Dict[str, Any]:
        """检查自有服务器/GitHub 最新版本（优先服务器新版本，服务器未更新时回退 GitHub）。"""
        now = time.time()
        if not force and self._update_cache and now - self._update_cache_at < 120:
            return dict(self._update_cache)

        current = self._plugin_version() or "0.0.0"
        # 每次检查先复位，避免上一次 GitHub 降级状态污染本次自有服务器（已验签）结果。
        self._update_tls_insecure = False
        server_result = await self._check_server_update(current)
        if server_result and server_result.get("ok") and server_result.get("has_update"):
            self._update_cache = server_result
            self._update_cache_at = now
            return dict(server_result)

        github_result = await self._check_github_update(current)
        if github_result.get("ok") and github_result.get("has_update"):
            self._update_cache = github_result
            self._update_cache_at = now
            return dict(github_result)

        fallback = server_result if server_result and server_result.get("ok") else github_result
        self._update_cache = fallback
        self._update_cache_at = now
        return dict(fallback)

    @staticmethod
    def _select_update_asset(update: Dict[str, Any]):
        """按当前架构选择更新包；返回 (asset, error_message)。"""
        assets = [item for item in list(update.get("assets") or []) if isinstance(item, dict)]
        machine = str(platform.machine() or "").lower()
        is_arm = machine in {"aarch64", "arm64"}
        if is_arm:
            candidates = [item for item in assets if str(item.get("name") or "").endswith("-arm64.zip")]
        else:
            candidates = [
                item
                for item in assets
                if str(item.get("name") or "").endswith(".zip")
                and not str(item.get("name") or "").endswith("-arm64.zip")
            ]
        if not candidates:
            return None, "Release 中没有匹配当前架构的插件包"
        return candidates[0], ""

    async def _get_update_sha256(self, update: Dict[str, Any], asset: Dict[str, Any], insecure: bool) -> str:
        """读取更新包 SHA256（asset.digest 或同名 .sha256 资产）。

        ``insecure=True``（显式关闭 TLS 校验）时，不再把通过未校验通道下载的
        ``.sha256`` 资产当作可信校验值；仅接受 Release 元数据自带的 digest，
        且该 digest 只用于完整性校验，不构成来源认证。
        """
        expected_sha = ""
        digest = str(asset.get("digest") or "").strip()
        if digest.lower().startswith("sha256:"):
            expected_sha = digest.split(":", 1)[1].strip().lower()
        if expected_sha:
            return expected_sha
        if insecure:
            logger.warning(
                "TLS 证书校验已禁用：拒绝下载 .sha256 资产作为可信校验值（仅接受 Release 元数据 digest）"
            )
            return ""
        asset_name = str(asset.get("name") or "")
        sha_asset = next(
            (item for item in list(update.get("assets") or []) if str(item.get("name") or "") == asset_name + ".sha256"),
            None,
        )
        if not sha_asset:
            return ""
        timeout = aiohttp.ClientTimeout(total=15)
        connector = aiohttp.TCPConnector(ssl=False if insecure else build_tls_context())
        try:
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.get(str(sha_asset.get("url")), headers={"User-Agent": "freedeckCY"}) as resp:
                    if int(resp.status) != 200:
                        return ""
                    text = (await resp.text())[:4096]
                    match = re.search(r"\b([0-9a-fA-F]{64})\b", text)
                    return match.group(1).lower() if match else ""
        except Exception:
            return ""

    async def prepare_update_install(self) -> Dict[str, Any]:
        """准备交给 Decky 安装的更新信息（只取 URL/SHA256，不下载）。"""
        update = await self.check_update()
        if not update.get("ok"):
            return {"ok": False, "message": str(update.get("message") or "检查更新失败")}
        if not update.get("has_update"):
            return {
                "ok": False,
                "current": update.get("current", ""),
                "latest": update.get("latest", ""),
                "message": "当前已经是最新版本",
            }
        asset, error = self._select_update_asset(update)
        if error or asset is None:
            return {"ok": False, "message": error or "没有可用的更新包"}
        insecure = bool(
            (getattr(self, "_update_tls_insecure", False) or update.get("tls_insecure"))
            and update_insecure_tls_enabled()
        )
        if insecure:
            _warn_update_insecure_tls("更新安装信息准备")
        expected_sha = await self._get_update_sha256(update, asset, insecure)
        if not expected_sha:
            return {"ok": False, "message": "Release 缺少 SHA256 校验值，已拒绝安装"}
        return {
            "ok": True,
            "current": update.get("current", ""),
            "latest": update.get("latest", ""),
            "version": update.get("latest", ""),
            "url": str(asset.get("url") or ""),
            "filename": str(asset.get("name") or ""),
            "size": max(0, _safe_int(asset.get("size"), 0)),
            "sha256": expected_sha,
            "tls_insecure": insecure,
            "install_type": 2,
            "message": "更新信息已准备，可交给 Decky 安装",
        }

    async def download_update(self) -> Dict[str, Any]:
        """下载并校验官方 Release 更新包，返回本地路径（不自动覆盖插件）。"""
        update = await self.check_update()
        if not update.get("ok"):
            return {"ok": False, "message": str(update.get("message") or "检查更新失败")}
        if not update.get("has_update"):
            return {
                "ok": False,
                "current": update.get("current", ""),
                "latest": update.get("latest", ""),
                "message": "当前已经是最新版本",
            }
        asset, error = self._select_update_asset(update)
        if error or asset is None:
            return {"ok": False, "message": error or "没有可用的更新包"}
        update_insecure = bool(
            (getattr(self, "_update_tls_insecure", False) or update.get("tls_insecure"))
            and update_insecure_tls_enabled()
        )
        if update_insecure:
            _warn_update_insecure_tls("更新包下载")
        asset_name = str(asset.get("name") or "")
        asset_url = str(asset.get("url") or "")
        expected_sha = await self._get_update_sha256(update, asset, update_insecure)
        if not expected_sha:
            return {"ok": False, "message": "Release 缺少 SHA256 校验值，已拒绝下载"}
        target_dir = os.path.realpath(_default_update_download_dir())
        await asyncio.to_thread(os.makedirs, target_dir, exist_ok=True)
        target_path = os.path.join(target_dir, asset_name)
        digest_calc = hashlib.sha256()
        total = 0
        timeout = aiohttp.ClientTimeout(total=300, connect=20)
        try:
            connector = aiohttp.TCPConnector(ssl=False if update_insecure else build_tls_context())
            async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                async with session.get(asset_url, headers={"User-Agent": "freedeckCY"}) as resp:
                    if int(resp.status) != 200:
                        return {"ok": False, "message": f"下载更新包失败 HTTP {int(resp.status)}"}
                    fd, temp_path = tempfile.mkstemp(prefix=".freedeckcy_update_", suffix=".zip", dir=target_dir)
                    try:
                        with os.fdopen(fd, "wb") as fh:
                            async for chunk in resp.content.iter_chunked(1024 * 1024):
                                total += len(chunk)
                                if total > 256 * 1024 * 1024:
                                    raise ValueError("更新包超过 256MB")
                                digest_calc.update(chunk)
                                fh.write(chunk)
                            fh.flush()
                            os.fsync(fh.fileno())
                        actual_sha = digest_calc.hexdigest()
                        if expected_sha and actual_sha != expected_sha:
                            raise ValueError("更新包 SHA256 校验失败")
                        os.replace(temp_path, target_path)
                    except Exception:
                        try:
                            os.unlink(temp_path)
                        except OSError:
                            pass
                        raise
        except Exception as exc:
            return {"ok": False, "message": f"下载更新包失败: {exc}"}
        return {
            "ok": True,
            "current": update.get("current", ""),
            "latest": update.get("latest", ""),
            "path": _redact_update_path(target_path),
            "filename": asset_name,
            "size": total,
            "sha256": digest_calc.hexdigest(),
            "tls_insecure": bool(update_insecure),
            "message": "更新包已下载并校验；请用 Decky → 开发者 → 从文件安装插件",
        }
