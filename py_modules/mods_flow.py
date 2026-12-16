"""Mods 域：路径/元数据/压缩包/URL 下载安全/依赖分析/列表。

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

from tianyi_client import make_aiohttp_connector
import config
from archive_bundle import looks_like_multi_volume_name
from service_common import _launch_external, _safe_int
from tianyi_store import TianyiInstalledGame

MOD_ZIP_MAX_FILES = 5000
MOD_ZIP_MAX_BYTES = 2 * 1024 * 1024 * 1024  # 2GB 解压后总量
MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS = 300
MOD_METADATA_AUTOFILL_CONFIDENCE = 0.4
MOD_URL_MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2GB 下载上限（实时累计）
MOD_URL_DOWNLOAD_TIMEOUT_SECONDS = 300  # aiohttp 单次请求总超时
MOD_URL_DOWNLOAD_SOCK_TIMEOUT_SECONDS = 60  # 连接/读取单次 socket 超时
MOD_URL_DOWNLOAD_MAX_REDIRECTS = 3  # 最多跟随 3 次重定向
MOD_URL_DOWNLOAD_CHUNK_BYTES = 1024 * 1024  # 流式写盘分块大小
MOD_URL_MAX_CONCURRENT_DOWNLOADS = 2  # 单实例并发下载上限
MOD_URL_DOWNLOAD_USER_AGENT = "freedeckCY-mod-installer/1.0"
MOD_URL_ARCHIVE_CONTENT_TYPES = frozenset(
    {
        "application/zip",
        "application/x-zip-compressed",
        "application/x-zip",
        "application/octet-stream",
        "binary/octet-stream",
        "application/x-download",
    }
)
MOD_URL_DOWNLOAD_ALLOW_HTTP = False
MOD_THUNDERSTORE_DOWNLOAD_TEMPLATE = (
    "https://thunderstore.io/package/download/{namespace}/{name}/{version}/"
)

class ModsFlowMixin:
    """Mods 域：路径/元数据/压缩包/URL 下载安全/依赖分析/列表。"""

    @staticmethod
    def _lazy_mod_module(module_name: str, label: str) -> Any:
        """延迟导入 Mod 核心模块，导入失败转成可读 ValueError。"""
        try:
            return importlib.import_module(module_name)
        except Exception as exc:
            raise ValueError(f"{label}核心模块不可用") from exc

    @staticmethod
    def _mod_manager_module() -> Any:
        """延迟导入 Mod 管理核心模块。

        核心模块与接线并行开发；这里延迟导入，模块缺失/导入失败时转成可读
        ValueError，避免拖垮插件其它功能与已有测试。
        """
        try:
            return importlib.import_module("mod_manager")
        except Exception as exc:
            raise ValueError("Mod 管理器核心模块不可用") from exc

    @classmethod
    def _mod_archive_module(cls) -> Any:
        """Mod 压缩包核心模块（mod_archive：zip/tar/7z/rar 安全检查与解压）。"""
        return cls._lazy_mod_module("mod_archive", "Mod 压缩包")

    @classmethod
    def _mod_metadata_module(cls) -> Any:
        """Mod 元数据核心模块（mod_metadata：元数据读取 / 依赖校验）。"""
        return cls._lazy_mod_module("mod_metadata", "Mod 元数据")

    @classmethod
    def _mod_source_module(cls) -> Any:
        """Mod 来源核心模块（mod_source：URL 解析 / Thunderstore 页面推导）。"""
        return cls._lazy_mod_module("mod_source", "Mod 来源")

    @classmethod
    def _mod_loader_module(cls) -> Any:
        """Mod 加载器核心模块（mod_loader：检测 / 安装加载器）。"""
        return cls._lazy_mod_module("mod_loader", "Mod 加载器")

    @classmethod
    def _mod_game_state_module(cls) -> Any:
        """游戏版本状态核心模块（mod_game_state：版本快照 / 更新检测）。"""
        return cls._lazy_mod_module("mod_game_state", "游戏版本状态")

    @classmethod
    def _mod_profile_io_module(cls) -> Any:
        """Mod 配置档案导入导出核心模块（mod_profile_io：文档构建/读写/计划）。"""
        return cls._lazy_mod_module("mod_profile_io", "Mod Profile 导入导出")

    async def _call_mod_core(
        self,
        module: Any,
        action: str,
        func_name: str,
        *args: Any,
        label: str = "Mod 管理器",
        **kwargs: Any,
    ) -> Any:
        """在线程中调用 Mod 核心模块函数并统一异常语义。

        核心模块是纯同步实现：放到线程里执行避免阻塞事件循环；
        模块抛出的 ValueError 原样保留可读信息，其余异常补上动作上下文。
        """
        func = getattr(module, func_name, None)
        if not callable(func):
            raise ValueError(f"{label}接口不可用：{func_name}")
        try:
            value = await asyncio.to_thread(func, *args, **kwargs)
        except asyncio.CancelledError:
            raise
        except ValueError as exc:
            raise ValueError(str(exc) or f"{action}失败") from exc
        except Exception as exc:
            raise ValueError(f"{action}失败：{exc}") from exc
        return dict(value) if isinstance(value, Mapping) else value

    async def _mod_manager_call(self, action: str, func_name: str, *args: Any, **kwargs: Any) -> Any:
        """调用 Mod 管理核心模块（异常语义见 :meth:`_call_mod_core`）。"""
        module = self._mod_manager_module()
        return await self._call_mod_core(module, action, func_name, *args, **kwargs)

    @staticmethod
    def _mod_result(value: Any) -> Dict[str, Any]:
        """把核心模块返回值归一化为 JSON-safe dict。"""
        if isinstance(value, Mapping):
            result = dict(value)
        elif value is None:
            result = {}
        else:
            result = {"value": value}
        if "message" not in result:
            result["message"] = ""
        return result

    def _mods_root(self) -> str:
        """Mod 管理器根目录：<config.DECKY_SEND_DIR>/mod_manager。"""
        root = str(getattr(config, "DECKY_SEND_DIR", "") or "").strip()
        if not root:
            raise ValueError("插件数据目录不可用，无法管理 Mod")
        return os.path.join(os.path.expanduser(root), "mod_manager")

    def _require_installed_game_root(self, game_id: str) -> Tuple[str, str]:
        """游戏必须已安装且安装目录存在，否则抛可读 ValueError。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        record = self._find_installed_record(game_id=target)
        install_path = str(getattr(record, "install_path", "") or "").strip() if record is not None else ""
        if not install_path:
            raise ValueError("游戏未安装或安装目录不存在")
        game_root = os.path.realpath(os.path.expanduser(install_path))
        if not os.path.isdir(game_root):
            raise ValueError("游戏未安装或安装目录不存在")
        return target, game_root

    @staticmethod
    def _mod_priority(value: Any, default: int = 100) -> int:
        """优先级归一化为整数（默认 100）。"""
        if value is None or (isinstance(value, str) and not value.strip()):
            return int(default)
        if isinstance(value, bool):
            raise ValueError("priority 必须是整数")
        try:
            return int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("priority 必须是整数") from exc

    @staticmethod
    def _mod_bool(value: Any, default: bool = True) -> bool:
        """Mod 开关归一化（兼容前端传 "false" 之类的字符串）。"""
        if isinstance(value, bool):
            return value
        if value is None:
            return default
        if isinstance(value, (int, float)):
            return bool(value)
        text = str(value).strip().lower()
        if text in {"1", "true", "yes", "on", "y"}:
            return True
        if text in {"0", "false", "no", "off", "n", ""}:
            return False
        return default

    @staticmethod
    def _mod_path_component(value: Any, label: str = "id") -> str:
        """校验可拼进目录名的标识（game_id / mod_id）：必须是单层安全名字。"""
        text = str(value or "").strip()
        if not text:
            raise ValueError(f"{label} is empty")
        if len(text) > 128:
            raise ValueError(f"{label} 过长（最多 128 字符）")
        if text in {".", ".."} or "/" in text or "\\" in text or ":" in text:
            raise ValueError(f"{label} 非法：{text!r}")
        if re.search(r"[\x00-\x1f\x7f]", text):
            raise ValueError(f"{label} 包含控制字符")
        return text

    def _require_installed_game_record(
        self, game_id: Any
    ) -> Tuple[TianyiInstalledGame, str, str]:
        """游戏必须已安装且安装目录存在；返回 ``(记录, game_id, game_root)``。"""
        target = self._mod_path_component(game_id, "game_id")
        record = self._find_installed_record(game_id=target)
        install_path = (
            str(getattr(record, "install_path", "") or "").strip()
            if record is not None
            else ""
        )
        if not install_path:
            raise ValueError("游戏未安装或安装目录不存在")
        game_root = os.path.realpath(os.path.expanduser(install_path))
        if not os.path.isdir(game_root):
            raise ValueError("游戏未安装或安装目录不存在")
        return record, target, game_root

    def _mod_steam_libraries(self) -> List[str]:
        """只读获取本机 Steam 库列表；核心模块不可用 / 扫描失败时返回空列表。"""
        try:
            module = self._mod_game_state_module()
        except ValueError:
            return []
        try:
            libraries = module.find_steam_libraries()
        except Exception as exc:  # 扫描失败不影响 Mod 管理主流程
            config.logger.warning("读取 Steam 库列表失败：%s", exc)
            return []
        result: List[str] = []
        for item in libraries or []:
            text = str(item or "").strip()
            if text and text not in result:
                result.append(text)
        return result

    def _mod_appid_has_manifest(self, appid: str) -> bool:
        """本机 Steam 库里是否存在该 AppID 的 appmanifest（真实安装证明）。"""
        text = str(appid or "").strip()
        if not text.isdigit() or int(text) <= 0:
            return False
        try:
            module = self._mod_game_state_module()
            libraries = self._mod_steam_libraries()
            if not libraries:
                return False
            return module.find_appmanifest(text, libraries) is not None
        except Exception as exc:
            config.logger.warning("校验 Steam AppID 失败 appid=%s：%s", text, exc)
            return False

    def _mod_game_appid_with_source(
        self, record: Any, game_id: str
    ) -> Tuple[str, str]:
        """解析真实 Steam AppID，返回 ``(appid, source)``。

        source 取值：``catalog``（目录条目里的真实 AppID，最可信）/
        ``record``（安装记录 steam_app_id，且本机 appmanifest 证实）/
        ``game_id``（数字 game_id，且本机 appmanifest 证实）/ ``unknown``。

        安装记录的 steam_app_id 也可能是 Steam 快捷方式 AppID（非真实 Steam
        AppID），数字 game_id 也可能只是本地编号，因此这两者都必须能在本机
        Steam 库里找到对应 ``appmanifest_<appid>.acf`` 才使用；否则返回空串，
        避免把快捷方式 AppID / 任意数字当真实 AppID 去读游戏版本。
        """
        record_game_id = (
            str(getattr(record, "game_id", "") or "").strip()
            or str(game_id or "").strip()
        )
        # 1) 目录条目里的 steam_appid 是目录数据，可直接作为真实 AppID。
        catalog_appid = 0
        try:
            entry = self._catalog_entry_for_game(record_game_id)
            if entry is not None:
                catalog_appid = max(
                    0, _safe_int(getattr(entry, "steam_appid", 0), 0)
                )
        except Exception:
            catalog_appid = 0
        if catalog_appid > 0:
            return str(catalog_appid), "catalog"

        # 2) 安装记录 / 数字 game_id：必须有本机 appmanifest 确认。
        candidates: List[Tuple[str, str]] = []
        record_appid = max(0, _safe_int(getattr(record, "steam_app_id", 0), 0))
        if record_appid > 0:
            candidates.append((str(record_appid), "record"))
        text = str(game_id or "").strip()
        if text.isdigit():
            numeric = int(text)
            if numeric > 0 and numeric != record_appid:
                candidates.append((str(numeric), "game_id"))
        for appid, source in candidates:
            if self._mod_appid_has_manifest(appid):
                return appid, source
        return "", "unknown"

    def _mod_game_appid(self: Any, record: Any = None, game_id: str = "") -> str:
        """兼容入口：只返回真实 Steam AppID（无法确认时返回空串）。

        正常调用为 ``service._mod_game_appid(record, game_id)``（走 catalog 优先 +
        appmanifest 确认）；旧代码/测试也可能无绑定调用
        ``TianyiService._mod_game_appid(record, game_id)``，此时没有 catalog 上下文，
        只按「record.steam_app_id / 数字 game_id 能在本机 appmanifest 中找到」
        确认，否则返回空串。
        """
        if isinstance(self, ModsFlowMixin):
            return self._mod_game_appid_with_source(record, game_id)[0]
        real_record, raw_game_id = self, record
        if raw_game_id is None or (
            isinstance(raw_game_id, str) and not raw_game_id.strip()
        ):
            raw_game_id = game_id
        candidates: List[str] = []
        record_appid = max(0, _safe_int(getattr(real_record, "steam_app_id", 0), 0))
        if record_appid > 0:
            candidates.append(str(record_appid))
        text = str(getattr(raw_game_id, "game_id", "") or raw_game_id or "").strip()
        if text.isdigit():
            numeric = str(int(text))
            if int(numeric) > 0 and numeric not in candidates:
                candidates.append(numeric)
        if not candidates:
            return ""
        try:
            module = importlib.import_module("mod_game_state")
            libraries = module.find_steam_libraries()
        except Exception:
            return ""
        for appid in candidates:
            try:
                if module.find_appmanifest(appid, libraries) is not None:
                    return appid
            except Exception:
                continue
        return ""

    def _mod_game_dir(self, game_id: Any, *, create: bool = False) -> str:
        """``<mods_root>/<game_id>`` 的安全绝对路径（拒绝符号链接 / 越界）。"""
        target = self._mod_path_component(game_id, "game_id")
        root = os.path.realpath(self._mods_root())
        game_dir = os.path.join(root, target)
        if create:
            os.makedirs(game_dir, mode=0o700, exist_ok=True)
        if os.path.islink(game_dir):
            raise ValueError("Mod 目录不能是符号链接")
        try:
            inside = os.path.commonpath([root, os.path.realpath(game_dir)]) == root
        except ValueError:
            inside = False
        if not inside:
            raise ValueError("Mod 目录越界，已拒绝")
        return game_dir

    def _game_mod_metadata_dir(self, game_id: Any) -> str:
        """``<mods_root>/<game_id>/metadata``（不创建目录）。"""
        return os.path.join(self._mod_game_dir(game_id), "metadata")

    def _write_game_mod_metadata(
        self,
        game_id: Any,
        mod_id: Any,
        metadata: Mapping[str, Any],
        *,
        source_path: str = "",
    ) -> Dict[str, Any]:
        """把 Mod 元数据以 0600 原子写入元数据文件。

        写入位置固定为 ``<mods_root>/<game_id>/metadata/<mod_id>.json``；
        只写 Mod 管理器自己的数据目录，绝不写游戏目录。返回实际写入的 JSON。
        """
        target_game = self._mod_path_component(game_id, "game_id")
        target_mod = self._mod_path_component(mod_id, "mod_id")
        payload: Dict[str, Any] = dict(metadata) if isinstance(metadata, Mapping) else {}
        payload["game_id"] = target_game
        payload["mod_id"] = target_mod
        payload["stored_at"] = time.time()
        if source_path:
            payload["source"] = str(source_path)[:4096]
        game_dir = self._mod_game_dir(target_game, create=True)
        directory = os.path.join(game_dir, "metadata")
        os.makedirs(directory, mode=0o700, exist_ok=True)
        if os.path.islink(directory) or not os.path.isdir(directory):
            raise ValueError("Mod 元数据目录被占用，无法写入")
        try:
            os.chmod(directory, 0o700)
        except OSError:
            pass
        target = os.path.join(directory, target_mod + ".json")
        fd, temp_path = tempfile.mkstemp(
            prefix=".mod_metadata_", suffix=".json", dir=directory
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle, ensure_ascii=False, separators=(",", ":"))
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temp_path, 0o600)
            os.replace(temp_path, target)
            temp_path = ""
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass
        finally:
            if temp_path:
                try:
                    os.unlink(temp_path)
                except OSError:
                    pass
        return payload

    def _read_game_mod_metadata(self, game_id: Any, mod_id: Any) -> Dict[str, Any]:
        """读取已安装 Mod 的元数据文件；缺失 / 损坏 / 非法时返回空 dict。"""
        try:
            target_game = self._mod_path_component(game_id, "game_id")
            target_mod = self._mod_path_component(mod_id, "mod_id")
            path = os.path.join(
                self._game_mod_metadata_dir(target_game), target_mod + ".json"
            )
            if os.path.islink(path) or not os.path.isfile(path):
                return {}
            if os.path.getsize(path) > 1024 * 1024:
                return {}
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError, UnicodeError):
            return {}
        return dict(data) if isinstance(data, Mapping) else {}

    def _remove_game_mod_metadata(self, game_id: Any, mod_id: Any) -> bool:
        """删除已卸载 Mod 的 metadata sidecar（best-effort，失败不抛异常）。

        只删除 ``<mods_root>/<game_id>/metadata/<mod_id>.json``；非法 id / 符号
        链接 / 缺失文件都安全返回 False。
        """
        try:
            target_game = self._mod_path_component(game_id, "game_id")
            target_mod = self._mod_path_component(mod_id, "mod_id")
            path = os.path.join(
                self._game_mod_metadata_dir(target_game), target_mod + ".json"
            )
        except ValueError:
            return False
        try:
            if os.path.islink(path) or not os.path.isfile(path):
                return False
            os.unlink(path)
            return True
        except OSError as exc:
            config.logger.debug(
                "删除 Mod 元数据失败 game=%s mod=%s: %s", game_id, mod_id, exc
            )
            return False

    def _game_mod_files_metadata(
        self, game_id: Any, mod_id: Any
    ) -> Dict[str, Any]:
        """从已安装 Mod 的文件目录惰性读取元数据（旧版 Mod 无 sidecar 时兜底）。

        读取位置固定为 ``<mods_root>/<game_id>/mods/<mod_id>/files/``：只读扫描，
        拒绝符号链接 / 越界目录；``mod_metadata.read_metadata`` 只识别 manifest /
        README / 加载器结构，不会读取 Mod 二进制。返回低价值兜底（如仅从 ``files``
        目录名猜出名称且没有任何依赖 / manifest 证据）时返回空 dict，避免污染
        依赖图。
        """
        try:
            target_game = self._mod_path_component(game_id, "game_id")
            target_mod = self._mod_path_component(mod_id, "mod_id")
            game_dir = self._mod_game_dir(target_game)
            mods_dir = os.path.join(game_dir, "mods")
            mod_dir = os.path.join(mods_dir, target_mod)
            files_dir = os.path.join(mod_dir, "files")
            if os.path.islink(mod_dir) or os.path.islink(files_dir):
                return {}
            if not os.path.isdir(files_dir):
                return {}
            mods_real = os.path.realpath(mods_dir)
            files_real = os.path.realpath(files_dir)
            try:
                inside = os.path.commonpath([mods_real, files_real]) == mods_real
            except ValueError:
                inside = False
            if not inside:
                return {}
            module = self._mod_metadata_module()
            metadata = module.read_metadata(files_real)
            if not isinstance(metadata, Mapping):
                return {}
            result = dict(metadata)
        except Exception as exc:
            config.logger.debug(
                "读取旧 Mod 文件目录元数据失败 game=%s mod=%s: %s",
                game_id,
                mod_id,
                exc,
            )
            return {}
        dependencies = result.get("dependencies")
        has_dependencies = isinstance(dependencies, (list, tuple)) and bool(
            dependencies
        )
        try:
            confidence = float(result.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        if confidence < MOD_METADATA_AUTOFILL_CONFIDENCE and not has_dependencies:
            # 仅靠 ``files`` 目录名 / 文件名猜出来的低置信度结果没有价值。
            return {}
        return result

    def _game_mod_metadata_map(
        self, game_id: Any, mod_ids: Sequence[Any]
    ) -> Dict[str, Dict[str, Any]]:
        """批量读取多个 Mod 的元数据文件；缺失/损坏的条目直接跳过。

        旧版本安装的 Mod 可能没有 metadata sidecar：此时 best-effort 从
        ``mods/<id>/files/`` 惰性读取，并在读取成功后写回 sidecar（0600 原子；
        写回失败忽略），后续 list / 依赖分析无需重复扫描文件目录。
        """
        result: Dict[str, Dict[str, Any]] = {}
        seen: set = set()
        for raw_id in mod_ids or []:
            mod_id = str(raw_id or "").strip()
            if not mod_id or mod_id in seen:
                continue
            seen.add(mod_id)
            metadata = self._read_game_mod_metadata(game_id, mod_id)
            if not metadata:
                metadata = self._game_mod_files_metadata(game_id, mod_id)
                if metadata:
                    try:
                        self._write_game_mod_metadata(
                            game_id, mod_id, metadata
                        )
                    except Exception as exc:
                        config.logger.debug(
                            "回写旧 Mod 元数据失败 game=%s mod=%s: %s",
                            game_id,
                            mod_id,
                            exc,
                        )
            if metadata:
                result[mod_id] = metadata
        return result

    @staticmethod
    def _mod_metadata_scalar(value: Any, limit: int = 2000) -> str:
        """把元数据标量清洗成受限长度的单行文本（其它类型返回空串）。"""
        if isinstance(value, str):
            text = value
        elif isinstance(value, (int, float)) and not isinstance(value, bool):
            text = str(value)
        else:
            return ""
        text = re.sub(r"[\x00-\x1f\x7f]", " ", text).strip()
        return text[:limit]

    @classmethod
    def _sanitize_mod_metadata(cls, metadata: Mapping[str, Any]) -> Dict[str, Any]:
        """收敛元数据为 list/依赖分析可直接使用的 JSON-safe 字段。"""
        clean: Dict[str, Any] = {}
        for key, limit in (
            ("author", 200),
            ("description", 2000),
            ("loader", 40),
            ("kind", 40),
        ):
            text = cls._mod_metadata_scalar(metadata.get(key), limit)
            # author/description 允许为空串（保持字段齐全，便于 UI 直接展示）；
            # loader/kind 必有值，空值时不覆盖 mod_manager 的条目。
            if text or key in {"author", "description"}:
                clean[key] = text
        confidence = metadata.get("confidence")
        if isinstance(confidence, (int, float)) and not isinstance(confidence, bool):
            clean["confidence"] = round(max(0.0, min(1.0, float(confidence))), 2)
        dependencies = metadata.get("dependencies")
        if isinstance(dependencies, (list, tuple)):
            cleaned_dependencies: List[Dict[str, Any]] = []
            for item in list(dependencies)[:256]:
                if not isinstance(item, Mapping):
                    continue
                dep_id = cls._mod_metadata_scalar(item.get("id"), 200)
                if not dep_id:
                    continue
                cleaned_dependencies.append(
                    {
                        "id": dep_id,
                        "version": cls._mod_metadata_scalar(item.get("version"), 64),
                        "required": bool(item.get("required", True)),
                    }
                )
            clean["dependencies"] = cleaned_dependencies
        warnings = metadata.get("warnings")
        if isinstance(warnings, (list, tuple)):
            cleaned_warnings: List[str] = []
            for item in list(warnings)[:64]:
                text = cls._mod_metadata_scalar(item, 300)
                if text and text not in cleaned_warnings:
                    cleaned_warnings.append(text)
            clean["warnings"] = cleaned_warnings
        # URL 安装来源信息（sidecar 里的 source 是 dict；本地安装是路径字符串，
        # 清洗后为空 dict，list 行为与旧版本完全一致）。
        source = cls._sanitize_mod_source(metadata.get("source"))
        if source:
            clean["source"] = source
        return clean

    @classmethod
    def _sanitize_mod_source(cls, value: Any) -> Dict[str, Any]:
        """清洗安装来源（metadata sidecar 的 ``source`` 字段）。

        只保留 JSON-safe 固定字段并限制长度；本地安装的 source 是路径字符串，
        不是 Mapping，直接返回空 dict（保持既有 list 行为不变）。

        除 URL 直链 / Thunderstore 字段外，还保留 GameBanana / Nexus 安装记录
        需要的来源标识（``mod_id`` / ``file_id`` / ``game_domain``），供「检查
        Mod 更新」按原来源查询最新版本；kind 只允许
        ``thunderstore / gamebanana / nexus / direct``。
        """
        if not isinstance(value, Mapping):
            return {}
        clean: Dict[str, Any] = {
            "kind": "direct",
            "url": "",
            "page_url": "",
            "namespace": "",
            "name": "",
            "version": "",
            "community": "",
            "sha256": "",
            "filename": "",
            "game_domain": "",
            "game_name": "",
        }
        for key, limit in (
            ("kind", 40),
            ("url", 4096),
            ("page_url", 4096),
            ("namespace", 200),
            ("name", 200),
            ("version", 64),
            ("community", 200),
            ("sha256", 64),
            ("filename", 200),
            ("game_domain", 200),
            ("game_name", 200),
        ):
            text = cls._mod_metadata_scalar(value.get(key), limit)
            if text and key in {"url", "page_url"}:
                # 来源地址只保留 http(s)，避免把 file:/javascript: 之类写进 sidecar。
                if (urlparse(text).scheme or "").lower() not in {"http", "https"}:
                    text = ""
            clean[key] = text
        sha = str(clean.get("sha256") or "").strip().lower()
        if sha:
            if len(sha) == 64 and all(char in "0123456789abcdef" for char in sha):
                clean["sha256"] = sha
            else:
                clean["sha256"] = ""
        for key in ("downloaded_at", "updated_at", "mod_id", "file_id", "game_id"):
            number = value.get(key)
            if isinstance(number, bool) or number is None:
                continue
            if isinstance(number, (int, float)):
                clean[key] = max(0, int(number))
            elif isinstance(number, str) and number.strip().isdigit():
                clean[key] = int(number.strip())
        # 没有 url/page_url/namespace/... 任何有效信息的 source（如空 dict）直接丢弃，
        # 避免旧数据在 list 里出现空 source。
        if not any(
            clean.get(key)
            for key in (
                "url",
                "page_url",
                "namespace",
                "name",
                "version",
                "community",
                "sha256",
                "filename",
                "game_domain",
                "game_name",
                "mod_id",
                "file_id",
            )
        ) and "downloaded_at" not in clean:
            return {}
        # kind 只允许 thunderstore / gamebanana / nexus / direct；缺省/未知归一为 direct。
        # 兼容只带来源名字段（``source``）的旧记录。
        kind = str(clean.get("kind") or "").strip().lower()
        if not kind:
            kind = cls._mod_metadata_scalar(value.get("source"), 40).strip().lower()
        clean["kind"] = (
            kind if kind in {"thunderstore", "gamebanana", "nexus"} else "direct"
        )
        return clean

    @classmethod
    def _merge_game_mod_metadata(
        cls, items: Any, metadata_map: Mapping[str, Mapping[str, Any]]
    ) -> int:
        """把元数据合并进 list_mods 条目（仅补充元数据字段），返回合并数量。"""
        merged = 0
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            metadata = metadata_map.get(str(item.get("id") or "").strip())
            if not metadata:
                continue
            clean = cls._sanitize_mod_metadata(metadata)
            if not clean:
                continue
            item.update(clean)
            merged += 1
        return merged

    def _mod_archive_runner(self) -> Any:
        """把插件内置的 7z 适配成 mod_archive 的 runner。

        优先使用插件 runtime 自带的 7zz（Steam Deck 上通常没有系统 7z）；
        找不到内置命令时返回 None，由 mod_archive 自行在 PATH 里查找 7z，
        都找不到时核心模块会给出可读错误。
        """
        try:
            manager = getattr(self, "seven_zip", None)
            binary = manager._resolve_binary_path() if manager is not None else ""
        except Exception:
            return None
        binary_text = str(binary or "").strip()
        if not binary_text:
            return None

        def runner(argv: Sequence[str], cwd: Optional[str] = None):
            command = list(argv or [])
            if command:
                command[0] = binary_text
            else:
                command = [binary_text]
            return subprocess.run(
                command,
                cwd=cwd,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
                timeout=MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS,
            )

        return runner

    @staticmethod
    def _mod_archive_value_error(exc: BaseException) -> ValueError:
        """把压缩包核心模块的可读错误转成服务层 ValueError（保留可操作提示）。"""
        message = str(exc or "").strip() or "Mod 压缩包处理失败"
        if (
            "路径穿越" in message
            or "绝对路径" in message
            or "盘符" in message
            or "越界" in message
        ):
            prefix = "Mod 压缩包包含越界路径，已拒绝："
        elif "解压后总大小超过上限" in message or "体积超过上限" in message:
            prefix = "Mod 压缩包解压后体积超过上限："
        elif "文件数超过上限" in message:
            prefix = "Mod 压缩包文件数超过上限："
        elif "符号链接" in message or "链接" in message:
            prefix = "Mod 压缩包包含符号链接，已拒绝："
        elif "加密" in message:
            prefix = "Mod 压缩包包含加密条目，已拒绝："
        elif "分卷" in message:
            prefix = "Mod 压缩包是分卷压缩包，暂不支持："
        elif "7-Zip" in message or "7z" in message:
            prefix = "解压 7z/rar 压缩包失败："
        else:
            prefix = "Mod 压缩包无效或不可用："
        return ValueError(prefix + message + "；请解压为 zip 或选择文件夹后重试")

    def _extract_mod_archive_source(
        self, archive_path: str, *, label: str = "Mod"
    ) -> Tuple[str, str]:
        """用 mod_archive 安全解压压缩包到临时目录。

        返回 ``(源目录, 临时根目录)``；调用方负责在 finally 里清理临时根目录。
        解压前先 inspect 检查格式/条目/体积，失败时转成可读 ValueError。
        """
        archive_module = self._mod_archive_module()
        runner = self._mod_archive_runner()
        temp_dir = tempfile.mkdtemp(prefix="freedeckcy_mod_")
        extract_root = os.path.join(temp_dir, "source")
        try:
            os.makedirs(extract_root, exist_ok=True)
            try:
                archive_module.inspect_archive(
                    archive_path,
                    max_files=MOD_ZIP_MAX_FILES,
                    max_bytes=MOD_ZIP_MAX_BYTES,
                    runner=runner,
                )
                extracted = archive_module.extract_archive(
                    archive_path,
                    extract_root,
                    runner=runner,
                    max_files=MOD_ZIP_MAX_FILES,
                    max_bytes=MOD_ZIP_MAX_BYTES,
                )
            except archive_module.ArchiveError as exc:
                raise self._mod_archive_value_error(exc) from exc
            extracted_data = dict(extracted) if isinstance(extracted, Mapping) else {}
            source_root = str(extracted_data.get("source_root") or extract_root)
            if not os.path.isdir(source_root):
                raise ValueError(f"{label} 压缩包解压结果无效")
            if not extracted_data.get("files"):
                raise ValueError(f"{label} 压缩包为空（不包含任何文件）")
            return source_root, temp_dir
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @staticmethod
    def _mod_source_name_hint(source_path: str) -> str:
        """压缩包文件名 stem 作为最低优先级的 Mod 名称候选。

        压缩包会解压到临时目录，若直接让 mod_manager 用源目录名兜底，会把临时目录
        名（如 ``source``）当成 Mod 名。安装前先从用户选择的压缩包文件名取出
        stem（``CoolMod-1.2.zip`` → ``CoolMod-1.2``），只在用户未指定名称且
        manifest / README 等元数据都没有给出名称时使用。
        """
        raw = str(source_path or "").strip()
        if not raw:
            return ""
        name = os.path.basename(raw.replace("\\", "/"))
        lowered = name.lower()
        for suffix in (".tar.gz", ".tgz", ".zip", ".7z", ".rar", ".tar"):
            if lowered.endswith(suffix):
                name = name[: -len(suffix)]
                break
        name = re.sub(r"[\x00-\x1f\x7f]", " ", name).strip()
        return name[:200]

    def _prepare_mod_source(self, source_path: str) -> Tuple[str, str]:
        """把 Mod 来源（目录 / zip / tar / 7z / rar）变成可安装目录。

        返回 ``(源目录, 临时根目录)``；目录来源的临时根目录为空串，由调用方
        只在临时根目录非空时清理（用户目录绝不删除）。
        """
        raw = str(source_path or "").strip()
        if not raw:
            raise ValueError("请选择 Mod 文件夹或 zip 压缩包（支持 zip/tar/7z/rar）")
        path = os.path.realpath(os.path.expanduser(raw))
        if not os.path.exists(path):
            raise ValueError("Mod 来源不存在")
        if os.path.isdir(path):
            return path, ""
        if not os.path.isfile(path):
            raise ValueError("Mod 来源不是有效的文件或目录")
        if looks_like_multi_volume_name(path):
            raise ValueError(
                "检测到分卷压缩包，暂不支持直接处理，请解压为 zip 或选择文件夹后重试"
            )
        return self._extract_mod_archive_source(path, label="Mod")

    def _prepare_loader_source(self, source_path: str) -> Tuple[str, str]:
        """把 Mod 加载器来源（目录 / 压缩包）变成可安装目录。"""
        raw = str(source_path or "").strip()
        if not raw:
            raise ValueError("请选择加载器文件夹或压缩包")
        path = os.path.realpath(os.path.expanduser(raw))
        if not os.path.exists(path):
            raise ValueError("加载器来源不存在")
        if os.path.isdir(path):
            return path, ""
        if not os.path.isfile(path):
            raise ValueError("加载器来源不是有效的文件或目录")
        if looks_like_multi_volume_name(path):
            raise ValueError(
                "检测到分卷压缩包，暂不支持直接处理，请合并分卷或解压为文件夹后重试"
            )
        return self._extract_mod_archive_source(path, label="Mod 加载器")

    def _read_mod_source_metadata(
        self, source_dir: str, source_path: str = ""
    ) -> Dict[str, Any]:
        """读取 Mod 源目录元数据（失败不阻断安装，只记日志）。

        返回的 ``source`` 使用用户传入的来源路径（而非临时解压目录），便于持久化。
        """
        module = self._mod_metadata_module()
        try:
            metadata = module.read_metadata(source_dir)
        except Exception as exc:
            config.logger.warning("读取 Mod 元数据失败 source=%s: %s", source_dir, exc)
            return {}
        result = dict(metadata) if isinstance(metadata, Mapping) else {}
        display_source = str(source_path or "").strip()
        if display_source:
            try:
                display_source = os.path.abspath(os.path.expanduser(display_source))
            except (OSError, ValueError):
                pass
            result["source"] = display_source[:4096]
        return result

    def _parse_mod_source_url(
        self, url: Any, *, allow_direct: bool = True, allow_hosts: Any = None
    ) -> Dict[str, Any]:
        """调用 mod_source 解析 Mod 来源地址，非法地址转成可读 ValueError。

        mod_source 对 URL 问题不抛异常（返回 ``ok=False``），这里统一转成
        ValueError，让 callable 层返回可读中文错误；成功时返回归一化字段 dict。
        """
        module = self._mod_source_module()
        parse = getattr(module, "parse_source_url", None)
        if not callable(parse):
            raise ValueError("Mod 来源解析接口不可用")
        text = str(url or "").strip()
        if not text:
            raise ValueError("请提供 Mod 的下载地址")
        try:
            parsed = parse(text, allow_direct=allow_direct, allow_hosts=allow_hosts)
        except TypeError:
            # allow_hosts 配置类型错误属于调用方配置问题，原样抛出便于排查。
            raise
        except ValueError as exc:
            raise ValueError(str(exc) or "Mod 来源地址无效") from exc
        except Exception as exc:
            raise ValueError(f"Mod 来源地址解析失败：{exc}") from exc
        result = dict(parsed) if isinstance(parsed, Mapping) else {}
        if not result.get("ok"):
            raise ValueError(str(result.get("error") or "Mod 来源地址无效"))
        kind = str(result.get("kind") or "").strip().lower()
        if kind not in {"thunderstore", "direct"}:
            raise ValueError("不支持的 Mod 来源类型")
        return result

    def _resolve_mod_download_url(self, parsed: Mapping[str, Any]) -> str:
        """从解析结果取下载直链；Thunderstore 缺 download_url 时按规范构造。"""
        download_url = str(parsed.get("download_url") or "").strip()
        if download_url:
            return download_url
        kind = str(parsed.get("kind") or "").strip().lower()
        if kind == "thunderstore":
            namespace = str(parsed.get("namespace") or "").strip()
            name = str(parsed.get("name") or "").strip()
            version = str(parsed.get("version") or "").strip()
            if namespace and name and version:
                return MOD_THUNDERSTORE_DOWNLOAD_TEMPLATE.format(
                    namespace=quote(namespace, safe=""),
                    name=quote(name, safe=""),
                    version=quote(version, safe=""),
                )
            raise ValueError(
                "Thunderstore 页面地址缺少版本信息，无法确定下载地址，"
                "请改用带版本号的下载链接"
            )
        raise ValueError("该 Mod 来源没有可用的下载地址，请提供 https .zip 直链")

    @staticmethod
    def _mod_source_sidecar(
        parsed: Mapping[str, Any], *, sha256: str, downloaded_at: int
    ) -> Dict[str, Any]:
        """构造写入 metadata sidecar 的 source 摘要（固定字段、JSON-safe）。"""

        def _text(key: str, limit: int = 4096) -> str:
            return str(parsed.get(key) or "").strip()[:limit]

        kind = _text("kind", 40).lower()
        return {
            "kind": kind if kind in {"thunderstore", "direct"} else "direct",
            "url": _text("normalized"),
            "page_url": _text("page_url"),
            "namespace": _text("namespace", 200),
            "name": _text("name", 200),
            "version": _text("version", 64),
            "community": _text("community", 200),
            "sha256": str(sha256 or "").strip().lower(),
            "downloaded_at": int(downloaded_at),
        }

    @staticmethod
    def _mod_url_host_is_local(host: str) -> bool:
        """判断主机名是否本机 / 私有地址（下载 URL 的纵深防御）。"""
        text = str(host or "").strip().lower().strip("[]").rstrip(".")
        if not text:
            return True
        if text == "localhost" or text.endswith(".localhost"):
            return True
        if text.endswith((".local", ".internal", ".home.arpa")):
            return True
        try:
            address = ipaddress.ip_address(text)
        except ValueError:
            return False
        return bool(
            address.is_private
            or address.is_loopback
            or address.is_link_local
            or address.is_reserved
            or address.is_multicast
            or address.is_unspecified
        )

    @classmethod
    def _validate_mod_download_url(
        cls, url: Any, *, label: str = "下载地址", allow_http: bool = False
    ) -> str:
        """校验（并把 fragment 去掉）真正的下载地址：仅 https、无 userinfo、443。"""
        text = str(url or "").strip()
        if not text:
            raise ValueError(f"{label}为空")
        if len(text) > 4096:
            raise ValueError(f"{label}过长（最多 4096 字符）")
        if re.search(r"[\x00-\x1f\x7f\s]", text):
            raise ValueError(f"{label}包含控制字符或空白")
        try:
            parsed = urlparse(text)
        except ValueError as exc:
            raise ValueError(f"{label}格式无效") from exc
        scheme = (parsed.scheme or "").lower()
        if scheme != "https" and not (allow_http and scheme == "http"):
            raise ValueError(f"{label}必须使用 https（当前：{scheme or '空'}）")
        if parsed.username or parsed.password:
            raise ValueError(f"{label}不能包含用户名/密码")
        host = (parsed.hostname or "").strip().lower()
        if not host:
            raise ValueError(f"{label}缺少主机名")
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError(f"{label}端口非法") from exc
        if port not in (None, 443):
            if not (allow_http and scheme == "http"):
                raise ValueError(f"{label}端口必须是 443（当前：{port}）")
        if not allow_http and cls._mod_url_host_is_local(host):
            raise ValueError(f"{label}指向本机/私有地址，已拒绝")
        try:
            return parsed._replace(fragment="").geturl()
        except ValueError as exc:  # pragma: no cover - urlparse 已校验
            raise ValueError(f"{label}格式无效") from exc

    def _mod_url_download_guard(self) -> asyncio.Semaphore:
        """按事件循环懒创建下载并发信号量（避免跨 loop 复用 asyncio 原语）。"""
        loop = asyncio.get_running_loop()
        stored = getattr(self, "_mod_url_download_guard_state", None)
        if isinstance(stored, tuple) and len(stored) == 2 and stored[0] is loop:
            return stored[1]
        semaphore = asyncio.Semaphore(MOD_URL_MAX_CONCURRENT_DOWNLOADS)
        self._mod_url_download_guard_state = (loop, semaphore)
        return semaphore

    @staticmethod
    def _mod_url_header(headers: Any, name: str) -> str:
        """大小写不敏感地读取响应头（兼容 aiohttp CIMultiDict 与普通 dict）。"""
        value = None
        getter = getattr(headers, "get", None)
        if callable(getter):
            try:
                value = getter(name)
            except Exception:
                value = None
            if value is None:
                target = str(name).lower()
                items = getattr(headers, "items", None)
                if callable(items):
                    try:
                        for key, item in items():
                            if str(key).lower() == target:
                                value = item
                                break
                    except Exception:
                        value = None
        if value is None:
            return ""
        return str(value).strip()

    @staticmethod
    def _mod_size_label(num: Any) -> str:
        """把字节数格式化成可读文本（错误提示用）。"""
        try:
            value = float(num)
        except (TypeError, ValueError):
            return "上限"
        for unit, scale in (("GB", 1024.0**3), ("MB", 1024.0**2), ("KB", 1024.0)):
            if value >= scale:
                return f"{value / scale:.1f} {unit}"
        return f"{int(value)} B"

    @staticmethod
    def _mod_url_download_filename(
        headers: Any, final_url: str, filename_hint: str = ""
    ) -> str:
        """确定下载文件名：mod_source 提示 > Content-Disposition > URL 末段。"""
        candidates: List[str] = []
        hint = str(filename_hint or "").strip()
        if hint:
            candidates.append(hint)
        disposition = ModsFlowMixin._mod_url_header(headers, "Content-Disposition")
        if disposition:
            match = re.search(
                r'filename\*?\s*=\s*(?:UTF-8\'\')?"?([^";]+)"?',
                disposition,
                re.IGNORECASE,
            )
            if match:
                candidates.append(unquote(match.group(1).strip()))
        try:
            path = urlparse(str(final_url or "")).path
            candidates.append(unquote(os.path.basename(path or "")))
        except ValueError:
            pass
        for raw in candidates:
            name = str(raw or "").strip().replace("\\", "/").rsplit("/", 1)[-1]
            name = re.sub(r"[\x00-\x1f\x7f]", "", name)
            name = re.sub(r'[<>:"|?*]', "_", name).strip(" .")
            if name:
                return name[:200]
        return "mod.zip"

    @staticmethod
    def _mod_url_archive_suffix(filename: str) -> str:
        """从文件名取安全的压缩包后缀（下载临时文件用；实际格式按内容识别）。"""
        lowered = str(filename or "").strip().lower()
        for suffix in (".tar.gz", ".tgz", ".tar", ".zip", ".7z", ".rar"):
            if lowered.endswith(suffix):
                return suffix
        return ".zip"

    async def _stream_mod_download(
        self,
        response: Any,
        temp_dir: str,
        final_url: str,
        filename_hint: str = "",
    ) -> Dict[str, Any]:
        """把响应体流式写进临时文件：实时限大小、算 sha256、记录元信息。"""
        headers = getattr(response, "headers", None) or {}
        filename = self._mod_url_download_filename(headers, final_url, filename_hint)
        suffix = self._mod_url_archive_suffix(filename)
        declared = self._mod_url_header(headers, "Content-Length")
        if declared.isdigit() and int(declared) > MOD_URL_MAX_DOWNLOAD_BYTES:
            raise ValueError(
                "Mod 下载内容超过大小上限"
                f"（{self._mod_size_label(MOD_URL_MAX_DOWNLOAD_BYTES)}）"
            )
        fd, path = tempfile.mkstemp(prefix="download_", suffix=suffix, dir=temp_dir)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        total = 0
        digest = hashlib.sha256()
        try:
            with os.fdopen(fd, "wb") as handle:
                content = getattr(response, "content", None)
                if content is None or not hasattr(content, "iter_chunked"):
                    raise ValueError("下载响应缺少内容，已中止")
                async for chunk in content.iter_chunked(MOD_URL_DOWNLOAD_CHUNK_BYTES):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MOD_URL_MAX_DOWNLOAD_BYTES:
                        raise ValueError(
                            "Mod 下载内容超过大小上限"
                            f"（{self._mod_size_label(MOD_URL_MAX_DOWNLOAD_BYTES)}）"
                        )
                    digest.update(chunk)
                    handle.write(chunk)
                handle.flush()
                os.fsync(handle.fileno())
        except BaseException:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        if total <= 0:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise ValueError("下载内容为空（0 字节），不是有效的 Mod 压缩包")
        content_type = self._mod_url_header(headers, "Content-Type")
        content_type = content_type.split(";", 1)[0].strip().lower()
        warning = ""
        if content_type and content_type not in MOD_URL_ARCHIVE_CONTENT_TYPES:
            # 以内容为准：类型不符只提示，解压前会由 mod_archive 做真实格式检查。
            warning = f"下载内容类型为 {content_type}，已按压缩包内容继续处理"
        return {
            "path": path,
            "size_bytes": total,
            "sha256": digest.hexdigest(),
            "filename": filename,
            "content_type": content_type,
            "content_type_warning": warning,
            "final_url": final_url,
            "temp_dir": temp_dir,
        }

    async def _download_mod_archive(
        self, url: Any, *, filename_hint: str = ""
    ) -> Dict[str, Any]:
        """下载 Mod 压缩包到 0700 临时目录，返回 ``{path,size_bytes,sha256,...}``。

        仅允许 https（测试可通过 ``MOD_URL_DOWNLOAD_ALLOW_HTTP`` 打开本地 http）；
        手动跟随重定向且最多 3 次、每一跳都重新校验 https/host；流式写盘实时
        限制 ``MOD_URL_MAX_DOWNLOAD_BYTES``；任何失败都会清理临时目录里的半成品。
        """
        allow_http = bool(MOD_URL_DOWNLOAD_ALLOW_HTTP)
        current = self._validate_mod_download_url(url, allow_http=allow_http)
        timeout = aiohttp.ClientTimeout(
            total=MOD_URL_DOWNLOAD_TIMEOUT_SECONDS,
            sock_connect=MOD_URL_DOWNLOAD_SOCK_TIMEOUT_SECONDS,
            sock_read=MOD_URL_DOWNLOAD_SOCK_TIMEOUT_SECONDS,
        )
        temp_dir = tempfile.mkdtemp(prefix="freedeckcy_mod_url_")
        try:
            os.chmod(temp_dir, 0o700)
        except OSError:
            pass
        try:
            async with self._mod_url_download_guard():
                try:
                    async with aiohttp.ClientSession(timeout=timeout, connector=make_aiohttp_connector()) as session:
                        redirects = 0
                        while True:
                            async with session.get(
                                current,
                                allow_redirects=False,
                                headers={
                                    "User-Agent": MOD_URL_DOWNLOAD_USER_AGENT,
                                    "Accept": "application/zip, application/octet-stream, */*",
                                },
                            ) as response:
                                status = int(getattr(response, "status", 0) or 0)
                                headers = getattr(response, "headers", None) or {}
                                if status in {301, 302, 303, 307, 308}:
                                    location = self._mod_url_header(headers, "Location")
                                    if not location:
                                        raise ValueError("下载重定向缺少目标地址")
                                    candidate = urljoin(current, location)
                                    current = self._validate_mod_download_url(
                                        candidate,
                                        label="重定向下载地址",
                                        allow_http=allow_http,
                                    )
                                    redirects += 1
                                    if redirects > MOD_URL_DOWNLOAD_MAX_REDIRECTS:
                                        raise ValueError(
                                            "下载重定向次数超过上限"
                                            f"（{MOD_URL_DOWNLOAD_MAX_REDIRECTS} 次）"
                                        )
                                    continue
                                if status < 200 or status >= 300:
                                    reason = str(
                                        getattr(response, "reason", "") or ""
                                    ).strip()
                                    detail = f"HTTP {status}"
                                    if reason:
                                        detail += f" {reason}"
                                    raise ValueError(f"下载 Mod 失败：{detail}")
                                return await self._stream_mod_download(
                                    response, temp_dir, current, filename_hint
                                )
                except aiohttp.ServerTimeoutError as exc:
                    raise ValueError(
                        "下载 Mod 超时"
                        f"（总超时 {MOD_URL_DOWNLOAD_TIMEOUT_SECONDS} 秒）"
                    ) from exc
                except asyncio.TimeoutError as exc:
                    raise ValueError(
                        "下载 Mod 超时"
                        f"（总超时 {MOD_URL_DOWNLOAD_TIMEOUT_SECONDS} 秒）"
                    ) from exc
                except aiohttp.ClientError as exc:
                    raise ValueError(f"下载 Mod 失败：{exc}") from exc
                except OSError as exc:
                    # 磁盘写入失败等本地 IO 问题同样转成可读错误，避免裸 OSError。
                    raise ValueError(f"下载 Mod 失败：保存临时文件失败（{exc}）") from exc
        except BaseException:
            shutil.rmtree(temp_dir, ignore_errors=True)
            raise

    @staticmethod
    def _mod_metadata_autofill(
        metadata: Mapping[str, Any],
        name: Any,
        version: Any,
        *,
        allow_low_confidence: bool = False,
    ) -> Tuple[str, str]:
        """name/version 为空时用元数据填充。

        压缩包解压后的源目录名来自临时目录，只有 manifest / README / 加载器结构
        等高置信度元数据（confidence >= 阈值）才会自动填充；用户直接选择的目录
        （``allow_low_confidence=True``）目录名本身有含义，允许用目录名兜底。
        """
        display_name = str(name or "").strip()
        display_version = str(version or "").strip()
        confidence = metadata.get("confidence") if isinstance(metadata, Mapping) else 0
        try:
            confidence_value = float(confidence)
        except (TypeError, ValueError):
            confidence_value = 0.0
        if allow_low_confidence or confidence_value >= MOD_METADATA_AUTOFILL_CONFIDENCE:
            if not display_name:
                display_name = str(metadata.get("name") or "").strip()
            if not display_version:
                display_version = str(metadata.get("version") or "").strip()
        return display_name, display_version

    def _game_mod_state_root(self) -> str:
        """游戏版本快照记录目录：``<mods_root>/game_state``。"""
        return os.path.join(self._mods_root(), "game_state")

    def _read_game_mod_game_state(
        self, game_root: str, appid: str, libraries: Any = None
    ) -> Dict[str, Any]:
        """读取游戏当前安装/版本状态（失败返回空 dict，不阻断安装）。

        ``libraries`` 传入本机 Steam 库列表时直接在库里查 appmanifest；否则交给
        core 从 ``game_root`` 反推库目录（仅适用于标准 Steam 安装路径）。
        """
        module = self._mod_game_state_module()
        try:
            if libraries is None:
                state = module.read_game_state(game_root, appid)
            else:
                state = module.read_game_state(
                    game_root, appid, libraries=libraries
                )
        except Exception as exc:
            config.logger.warning("读取游戏版本状态失败：%s", exc)
            return {}
        return dict(state) if isinstance(state, Mapping) else {}

    def _record_game_mod_game_state(
        self,
        game_id: str,
        game_root: str,
        appid: str,
        state: Optional[Mapping[str, Any]] = None,
    ) -> Dict[str, Any]:
        """记录游戏版本快照（安装 Mod 时刷新「安装时版本」基准）。"""
        module = self._mod_game_state_module()
        current = (
            dict(state)
            if isinstance(state, Mapping) and state
            else self._read_game_mod_game_state(game_root, appid)
        )
        if not current:
            raise ValueError("游戏版本状态不可用")
        record = module.record_state(self._game_mod_state_root(), game_id, current)
        return dict(record) if isinstance(record, Mapping) else {}

    async def _analyze_game_mod_dependencies(
        self, game_id: str, game_root: str
    ) -> Dict[str, Any]:
        """读取已安装 Mod 元数据并校验启用 Mod 的依赖关系。

        依赖图节点优先使用元数据 ``unique_id``（SMAPI UniqueID / Thunderstore
        Author-Mod），没有元数据时回退到 mod_manager 的 Mod id；已安装（含禁用）
        的 Mod 作为 ``available``，禁用 Mod 只用于满足依赖，不参与依赖分析。
        同一 ``unique_id`` 出现多次时（同一 Mod 的旧副本 / 启用与禁用并存）只保留
        一个节点，且启用状态优先于禁用状态。
        """
        listed_data = await self._mod_manager_call(
            "读取 Mod 列表", "list_mods", self._mods_root(), game_id, game_root
        )
        listed = self._mod_result(listed_data)
        items = [
            item for item in (listed.get("items") or []) if isinstance(item, Mapping)
        ]
        metadata_map = await asyncio.to_thread(
            self._game_mod_metadata_map,
            game_id,
            [str(item.get("id") or "") for item in items],
        )
        resolved_by_id: Dict[str, Dict[str, Any]] = {}
        order: List[str] = []
        for item in items:
            mod_id = str(item.get("id") or "").strip()
            if not mod_id:
                continue
            metadata = metadata_map.get(mod_id) or {}
            dependencies = metadata.get("dependencies")
            if not isinstance(dependencies, list):
                dependencies = []
            node_id = str(metadata.get("unique_id") or "").strip() or mod_id
            node_key = node_id.lower()
            node = {
                "id": node_id,
                "mod_id": mod_id,
                "name": str(item.get("name") or metadata.get("name") or mod_id),
                "version": str(item.get("version") or metadata.get("version") or ""),
                "dependencies": dependencies,
                "enabled": bool(item.get("enabled")),
            }
            existing = resolved_by_id.get(node_key)
            if existing is None:
                resolved_by_id[node_key] = node
                order.append(node_key)
            elif node["enabled"] and not existing["enabled"]:
                # 同 unique_id 去重：enabled 优先于 disabled（保留首次出现位置）。
                resolved_by_id[node_key] = node
        resolved: List[Dict[str, Any]] = [
            resolved_by_id[key] for key in order if key in resolved_by_id
        ]
        enabled_mods = [dict(mod) for mod in resolved if mod["enabled"]]
        available = {str(mod["id"]): str(mod.get("version") or "") for mod in resolved}
        metadata_module = self._mod_metadata_module()
        analysis = await self._call_mod_core(
            metadata_module,
            "校验 Mod 依赖",
            "validate_dependencies",
            enabled_mods,
            available=available,
            label="Mod 元数据",
        )
        clean = dict(analysis) if isinstance(analysis, Mapping) else {}
        return {
            "ok": bool(clean.get("ok")),
            "missing": list(clean.get("missing") or []),
            "mismatched": list(clean.get("mismatched") or []),
            "cycles": list(clean.get("cycles") or []),
            "order": list(clean.get("order") or []),
            "warnings": [str(item) for item in (clean.get("warnings") or [])],
            "mods": resolved,
            "enabled_mod_ids": [str(mod["id"]) for mod in enabled_mods],
            "disabled_mod_ids": [
                str(mod["id"]) for mod in resolved if not mod["enabled"]
            ],
        }

    async def list_game_mods(self, game_id: str) -> Dict[str, Any]:
        """列出已安装游戏的全部 Mod、冲突与配置档案（合并已保存的元数据）。"""
        target, game_root = self._require_installed_game_root(game_id)
        data = await self._mod_manager_call(
            "读取 Mod 列表", "list_mods", self._mods_root(), target, game_root
        )
        result = self._mod_result(data)
        result["game_root"] = game_root
        items = result.get("items")
        if isinstance(items, list):
            metadata_map = await asyncio.to_thread(
                self._game_mod_metadata_map,
                target,
                [str(item.get("id") or "") for item in items if isinstance(item, Mapping)],
            )
            self._merge_game_mod_metadata(items, metadata_map)
        return result
