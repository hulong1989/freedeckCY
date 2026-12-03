"""游戏启动配置存储。

数据落在 ``<config.DECKY_SEND_DIR>/game_profiles.json``：

- 目录 0700、文件 0600；
- 原子写入（mkstemp + os.replace + fsync）；
- 进程内线程锁（RLock），避免并发请求读改写互相覆盖；
- 文件损坏 / 结构非法时回退为空记录，不阻塞游戏库；
- 最多保留 5000 条（超出按 updated_at 淘汰最旧记录）。

每个 ``game_id`` 对应一条启动配置::

    {
        "game_id": "...",
        "launch_args": "",          # PC 启动参数，追加在 token 之后
        "emulator_args": "",        # 模拟器额外参数
        "env": {"KEY": "value"},    # 启动环境变量
        "proton_tool": "auto",      # auto / none / skip / 具体工具名
        "notes": "",
        "updated_at": 0,
    }

空的配置（全部为默认值）仍然允许保留，但 ``has_profile()`` 返回 False，
调用方据此判断用户是否真的配置过。

本模块只做纯本地 JSON 读写与字段规范化，不依赖 Decky 运行时，便于单元测试。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from typing import Any, Dict, Optional

import config

PROFILE_FILE_NAME = "game_profiles.json"
STORE_VERSION = 1
MAX_PROFILES = 5000

MAX_GAME_ID = 160
MAX_LAUNCH_ARGS = 2000
MAX_EMULATOR_ARGS = 2000
MAX_ENV_ITEMS = 32
MAX_ENV_VALUE = 500
MAX_NOTES = 2000
MAX_PROTON_TOOL = 120

DEFAULT_PROTON_TOOL = "auto"
# 这些取值表示“不写 per-game Proton 映射”，与 steam_shortcuts 的语义保持一致。
PROTON_TOOL_SKIP = frozenset({"none", "skip", "disabled"})

_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,63}$")
_PROTON_TOOL_RE = re.compile(r"^[A-Za-z0-9._-]+$")

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _now() -> int:
    return int(time.time())


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _clean_game_id(value: Any) -> str:
    return str(value or "").strip()[:MAX_GAME_ID]


def _clean_text(value: Any, limit: int) -> str:
    """去 NUL 并截断；其余内容原样保留（不做 shell 转义，写入方自行 quote）。"""
    text = str(value if value is not None else "")
    if "\x00" in text:
        text = text.replace("\x00", "")
    return text[: max(0, int(limit))]


def _normalize_env_key(value: Any) -> str:
    key = str(value or "").strip()
    if key.lower().startswith("export "):
        key = key[len("export ") :].strip()
    if not key or not _ENV_KEY_RE.match(key):
        return ""
    return key


def _normalize_env_value(value: Any) -> str:
    if value is None:
        return ""
    return _clean_text(value, MAX_ENV_VALUE)


def parse_env(value: Any) -> Dict[str, str]:
    """把 dict 或 ``"A=1\\nB=2"`` 字符串解析成环境变量字典。

    - 非法 key 直接丢弃；
    - 字符串每行必须含 ``=``，可选 ``export `` 前缀，``#`` 开头忽略；
    - 最多保留 ``MAX_ENV_ITEMS`` 项，value 截断到 500 且不含 NUL。
    """
    env: Dict[str, str] = {}
    if isinstance(value, Mapping):
        items: Iterable[Any] = value.items()
        for raw_key, raw_value in items:
            key = _normalize_env_key(raw_key)
            if not key or key in env:
                continue
            env[key] = _normalize_env_value(raw_value)
            if len(env) >= MAX_ENV_ITEMS:
                break
        return env
    if isinstance(value, (list, tuple)):
        lines: Iterable[Any] = value
    elif isinstance(value, str):
        lines = value.splitlines()
    else:
        return env
    for raw_line in lines:
        line = str(raw_line or "").strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            continue
        raw_key, raw_value = line.split("=", 1)
        key = _normalize_env_key(raw_key)
        if not key or key in env:
            continue
        env[key] = _normalize_env_value(raw_value.strip())
        if len(env) >= MAX_ENV_ITEMS:
            break
    return env


# ---------------------------------------------------------------------------
# 共享配置安全校验
# ---------------------------------------------------------------------------
#
# 共享启动配置服务端（Web 1.10.0）会过滤危险环境变量；插件端在“分享前”和
# “应用共享配置前”必须再做一次同样规则的校验，避免旧版服务端或异常响应把
# 危险变量写进本机启动脚本。规则：
#   - 精确拒绝 PATH/HOME/USER/SHELL/IFS/BASH_ENV/ENV；
#   - 拒绝 LD_/PYTHON/STEAM_COMPAT_/PROTON_/WINE/XDG_ 前缀。
# 前缀均按大写不区分大小写匹配（Linux env key 区分大小写，但拒绝更严格更安全）。

DANGEROUS_ENV_KEYS = frozenset({"PATH", "HOME", "USER", "SHELL", "IFS", "BASH_ENV", "ENV"})
DANGEROUS_ENV_PREFIXES = ("LD_", "PYTHON", "STEAM_COMPAT_", "PROTON_", "WINE", "XDG_")


def is_dangerous_env_key(key: Any) -> bool:
    """危险/非法环境变量 key 返回 True。"""
    text = str(key or "").strip()
    if not text:
        return True
    normalized = text.upper()
    if normalized in DANGEROUS_ENV_KEYS:
        return True
    return any(normalized.startswith(prefix) for prefix in DANGEROUS_ENV_PREFIXES)


def is_safe_env_key(key: Any) -> bool:
    """可安全分享/应用的环境变量 key。"""
    return bool(_normalize_env_key(key)) and not is_dangerous_env_key(key)


def sanitize_env(value: Any) -> Dict[str, str]:
    """解析 env（dict / ``A=1`` 文本）并剔除危险变量，保留可分享的安全 key。"""
    parsed = parse_env(value)
    return {key: item for key, item in parsed.items() if is_safe_env_key(key)}


def normalize_proton_tool(value: Any) -> str:
    """规范化 Proton 工具：空/auto/none/skip/disabled 或 ``[A-Za-z0-9._-]+``。"""
    text = str(value or "").strip()
    if not text:
        return DEFAULT_PROTON_TOOL
    if len(text) > MAX_PROTON_TOOL:
        return DEFAULT_PROTON_TOOL
    lowered = text.lower()
    if lowered == DEFAULT_PROTON_TOOL:
        return DEFAULT_PROTON_TOOL
    if lowered in PROTON_TOOL_SKIP:
        return lowered
    if _PROTON_TOOL_RE.match(text):
        return text
    return DEFAULT_PROTON_TOOL


def normalize_profile(raw: Any, game_id: str = "") -> Dict[str, Any]:
    """把任意输入规范化成一条合法 profile；非法字段回退默认值。"""
    data = raw if isinstance(raw, dict) else {}
    target_id = _clean_game_id(data.get("game_id")) or _clean_game_id(game_id)
    return {
        "game_id": target_id,
        "launch_args": _clean_text(data.get("launch_args", ""), MAX_LAUNCH_ARGS),
        "emulator_args": _clean_text(data.get("emulator_args", ""), MAX_EMULATOR_ARGS),
        "env": parse_env(data.get("env", {})),
        "proton_tool": normalize_proton_tool(data.get("proton_tool", DEFAULT_PROTON_TOOL)),
        "notes": _clean_text(data.get("notes", ""), MAX_NOTES),
        "updated_at": max(0, _safe_int(data.get("updated_at", 0), 0)),
    }


def empty_profile(game_id: str = "") -> Dict[str, Any]:
    return normalize_profile({}, game_id)


def is_default_profile(profile: Any) -> bool:
    """全默认（没有实际启动配置）返回 True。"""
    data = profile if isinstance(profile, dict) else {}
    if _clean_text(data.get("launch_args", ""), MAX_LAUNCH_ARGS).strip():
        return False
    if _clean_text(data.get("emulator_args", ""), MAX_EMULATOR_ARGS).strip():
        return False
    if parse_env(data.get("env", {})):
        return False
    if str(data.get("proton_tool", DEFAULT_PROTON_TOOL) or "").strip().lower() not in {
        DEFAULT_PROTON_TOOL,
        "",
    }:
        return False
    if _clean_text(data.get("notes", ""), MAX_NOTES).strip():
        return False
    return True


def has_profile(profile: Any) -> bool:
    """记录存在且至少有一个非默认字段时返回 True。"""
    if not isinstance(profile, dict):
        return False
    return bool(profile) and not is_default_profile(profile)


# ---------------------------------------------------------------------------
# 存储路径与读写
# ---------------------------------------------------------------------------


def profile_path() -> str:
    """启动配置默认路径；每次调用都重新读取 config，便于测试/运行期切换。"""
    return os.path.join(str(config.DECKY_SEND_DIR), PROFILE_FILE_NAME)


def _resolve_path(path: Optional[str]) -> str:
    raw = str(path or "").strip() or profile_path()
    return os.path.realpath(os.path.expanduser(raw))


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "profiles": {}}


def load(path: Optional[str] = None) -> Dict[str, Any]:
    """读取完整存储；不存在 / 损坏 / 结构非法时返回空 store。"""
    target = _resolve_path(path)
    if not target or not os.path.isfile(target):
        return _empty_store()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _empty_store()
    if not isinstance(data, dict):
        return _empty_store()
    raw_profiles = data.get("profiles")
    if not isinstance(raw_profiles, dict):
        return _empty_store()

    profiles: Dict[str, Dict[str, Any]] = {}
    for raw_game_id, raw in list(raw_profiles.items())[:MAX_PROFILES]:
        game_id = _clean_game_id(raw_game_id)
        if not game_id or not isinstance(raw, dict):
            continue
        profile = normalize_profile(raw, game_id)
        profile["game_id"] = game_id
        profiles[game_id] = profile
    return {"version": STORE_VERSION, "profiles": profiles}


def save(path: Optional[str], store: Dict[str, Any]) -> None:
    """原子写入 0600 文件，目录缺失时以 0700 创建。"""
    target = _resolve_path(path)
    if not target:
        raise ValueError("game profiles path is empty")
    payload = store if isinstance(store, dict) else _empty_store()
    profiles = payload.get("profiles")
    out = {
        "version": STORE_VERSION,
        "profiles": profiles if isinstance(profiles, dict) else {},
    }
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    fd, temp_path = tempfile.mkstemp(prefix=".game_profiles_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _prune_profiles(store: Dict[str, Any]) -> None:
    profiles = store.get("profiles")
    if not isinstance(profiles, dict) or len(profiles) <= MAX_PROFILES:
        return
    ordered = sorted(
        profiles.items(),
        key=lambda pair: (
            _safe_int((pair[1] or {}).get("updated_at"), 0) if isinstance(pair[1], dict) else 0,
            str(pair[0]),
        ),
    )
    for game_id, _ in ordered[: max(0, len(profiles) - MAX_PROFILES)]:
        profiles.pop(game_id, None)


# ---------------------------------------------------------------------------
# 对外读写接口
# ---------------------------------------------------------------------------


def get_profile(game_id: str, *, path: Optional[str] = None) -> Dict[str, Any]:
    """读取单个游戏的启动配置；不存在时返回全默认 profile（updated_at=0）。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        return empty_profile("")
    with _LOCK:
        store = load(path)
        raw = (store.get("profiles") or {}).get(target_id)
        if not isinstance(raw, dict):
            return empty_profile(target_id)
        profile = normalize_profile(raw, target_id)
        profile["game_id"] = target_id
        profile["updated_at"] = max(0, _safe_int(raw.get("updated_at"), profile["updated_at"]))
        return profile


def upsert_profile(
    game_id: str,
    *,
    launch_args: Optional[Any] = None,
    emulator_args: Optional[Any] = None,
    env: Optional[Any] = None,
    proton_tool: Optional[Any] = None,
    notes: Optional[Any] = None,
    path: Optional[str] = None,
    updated_at: Optional[int] = None,
) -> Dict[str, Any]:
    """新增/更新一条配置；参数为 None 表示保留原值，空字符串/空 dict 表示清空。

    返回写入后的规范化 profile（含 updated_at）。
    """
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    with _LOCK:
        store = load(path)
        profiles = store.setdefault("profiles", {})
        existing = profiles.get(target_id)
        profile = normalize_profile(existing, target_id) if isinstance(existing, dict) else empty_profile(target_id)
        if launch_args is not None:
            profile["launch_args"] = _clean_text(launch_args, MAX_LAUNCH_ARGS)
        if emulator_args is not None:
            profile["emulator_args"] = _clean_text(emulator_args, MAX_EMULATOR_ARGS)
        if env is not None:
            profile["env"] = parse_env(env)
        if proton_tool is not None:
            profile["proton_tool"] = normalize_proton_tool(proton_tool)
        if notes is not None:
            profile["notes"] = _clean_text(notes, MAX_NOTES)
        profile["game_id"] = target_id
        profile["updated_at"] = max(0, _safe_int(updated_at, 0)) if updated_at is not None else _now()
        profiles[target_id] = profile
        _prune_profiles(store)
        save(path, store)
        return dict(profile)


def delete_profile(game_id: str, *, path: Optional[str] = None) -> bool:
    """删除一条配置；返回是否真的删除了记录。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        return False
    with _LOCK:
        store = load(path)
        profiles = store.setdefault("profiles", {})
        if target_id not in profiles:
            return False
        profiles.pop(target_id, None)
        save(path, store)
        return True


def list_profiles(*, path: Optional[str] = None) -> Dict[str, Dict[str, Any]]:
    """返回全部 profile 的副本，供诊断/批量使用。"""
    with _LOCK:
        store = load(path)
        profiles = store.get("profiles") or {}
        return {
            str(game_id): normalize_profile(raw, str(game_id))
            for game_id, raw in profiles.items()
            if isinstance(raw, dict)
        }


# 简写 API 别名：get / upsert / delete / load（load 见上方定义）。
get = get_profile
upsert = upsert_profile
delete = delete_profile
