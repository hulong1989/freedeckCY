"""收藏 / 隐藏 / 最近游玩偏好存储。

数据落在 ``<config.DECKY_SEND_DIR>/library_prefs.json``：

- 目录 0700、文件 0600；
- 原子写入（mkstemp + os.replace + fsync）；
- 进程内线程锁，避免并发请求读改写互相覆盖；
- 文件损坏 / 结构非法时回退为空记录，不阻塞游戏库刷新。

每个 ``game_id`` 对应一条记录::

    {"favorite": bool, "hidden": bool, "last_played_at": int, "updated_at": int}

本模块只做纯本地 JSON 读写，不依赖 Decky 运行时，便于单元测试。
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from typing import Any, Dict, List, Optional

MAX_GAMES = 5000
STORE_VERSION = 1

_LOCK = threading.RLock()


def _now() -> int:
    return int(time.time())


def _safe_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _clean_game_id(value: Any) -> str:
    return str(value or "").strip()[:160]


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "games": {}}


def load_store(path: str) -> Dict[str, Any]:
    """读取偏好存储；不存在/损坏/结构非法时返回空 store。"""
    target = os.path.realpath(os.path.expanduser(str(path or "")))
    if not target or not os.path.isfile(target):
        return _empty_store()
    try:
        with open(target, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except Exception:
        return _empty_store()
    if not isinstance(data, dict) or not isinstance(data.get("games"), dict):
        return _empty_store()

    games: Dict[str, Dict[str, Any]] = {}
    for raw_game_id, raw in list(data["games"].items())[:MAX_GAMES]:
        game_id = _clean_game_id(raw_game_id)
        if not game_id or not isinstance(raw, dict):
            continue
        favorite = bool(raw.get("favorite"))
        hidden = bool(raw.get("hidden"))
        last_played_at = max(0, _safe_int(raw.get("last_played_at", 0), 0))
        updated_at = max(0, _safe_int(raw.get("updated_at", 0), 0))
        # 三项都为空说明该记录已无意义，读取时直接丢弃，避免文件无限膨胀。
        if not favorite and not hidden and last_played_at <= 0:
            continue
        games[game_id] = {
            "favorite": favorite,
            "hidden": hidden,
            "last_played_at": last_played_at,
            "updated_at": updated_at,
        }
    return {"version": STORE_VERSION, "games": games}


def save_store(path: str, data: Dict[str, Any]) -> None:
    """原子写入 0600 文件，目录缺失时以 0700 创建。"""
    target = os.path.realpath(os.path.expanduser(str(path or "")))
    if not target:
        raise ValueError("library prefs path is empty")
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # makedirs 的 mode 只对新建目录生效；已有目录也收紧到 0700（插件专属目录）。
    try:
        os.chmod(directory, 0o700)
    except OSError:
        pass

    fd, temp_path = tempfile.mkstemp(prefix=".library_prefs_", suffix=".json", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, separators=(",", ":"))
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(temp_path, 0o600)
        os.replace(temp_path, target)
    except Exception:
        try:
            os.unlink(temp_path)
        except OSError:
            pass
        raise


def _ensure_game(store: Dict[str, Any], game_id: str) -> Dict[str, Any]:
    games = store.setdefault("games", {})
    game = games.get(game_id)
    if not isinstance(game, dict):
        game = {"favorite": False, "hidden": False, "last_played_at": 0, "updated_at": 0}
        games[game_id] = game
    return game


def _drop_if_empty(store: Dict[str, Any], game_id: str, game: Dict[str, Any]) -> None:
    if game.get("favorite") or game.get("hidden") or _safe_int(game.get("last_played_at"), 0) > 0:
        return
    games = store.get("games")
    if isinstance(games, dict):
        games.pop(game_id, None)


def _prune_games(store: Dict[str, Any]) -> None:
    games = store.get("games")
    if not isinstance(games, dict) or len(games) <= MAX_GAMES:
        return
    ordered = sorted(
        games.items(),
        key=lambda pair: _safe_int((pair[1] or {}).get("updated_at"), 0) if isinstance(pair[1], dict) else 0,
    )
    for game_id, _ in ordered[: max(0, len(games) - MAX_GAMES)]:
        games.pop(game_id, None)


def _sorted_ids(games: Dict[str, Dict[str, Any]], field: str) -> List[str]:
    """按 updated_at 倒序（同一时间按 game_id）返回指定标记的 game_id。"""
    ids = [
        game_id
        for game_id, game in games.items()
        if isinstance(game, dict) and bool(game.get(field))
    ]
    ids.sort(key=lambda game_id: (-_safe_int(games[game_id].get("updated_at"), 0), game_id))
    return ids


def get_library_prefs(path: str) -> Dict[str, Any]:
    """返回收藏 / 隐藏 / 最近游玩摘要。"""
    with _LOCK:
        store = load_store(path)
        games = store["games"]
        favorites = _sorted_ids(games, "favorite")
        hidden = _sorted_ids(games, "hidden")
        recent = [
            {
                "game_id": game_id,
                "last_played_at": _safe_int(game.get("last_played_at"), 0),
            }
            for game_id, game in games.items()
            if isinstance(game, dict) and _safe_int(game.get("last_played_at"), 0) > 0
        ]
        recent.sort(key=lambda row: (-int(row["last_played_at"]), str(row["game_id"])))
        return {"favorites": favorites, "hidden": hidden, "recent": recent}


def set_game_favorite(path: str, game_id: str, favorite: bool) -> Dict[str, Any]:
    """设置收藏标记，返回最新收藏列表。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    value = bool(favorite)
    with _LOCK:
        store = load_store(path)
        game = _ensure_game(store, target_id)
        game["favorite"] = value
        game["updated_at"] = _now()
        _drop_if_empty(store, target_id, game)
        _prune_games(store)
        save_store(path, store)
        favorites = _sorted_ids(store.get("games") or {}, "favorite")
        return {"game_id": target_id, "favorite": value, "favorites": favorites}


def set_game_hidden(path: str, game_id: str, hidden: bool) -> Dict[str, Any]:
    """设置隐藏标记，返回最新隐藏列表。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    value = bool(hidden)
    with _LOCK:
        store = load_store(path)
        game = _ensure_game(store, target_id)
        game["hidden"] = value
        game["updated_at"] = _now()
        _drop_if_empty(store, target_id, game)
        _prune_games(store)
        save_store(path, store)
        hidden_ids = _sorted_ids(store.get("games") or {}, "hidden")
        return {"game_id": target_id, "hidden": value, "hidden_ids": hidden_ids}


def mark_game_played(path: str, game_id: str, timestamp: Optional[int] = None) -> Dict[str, Any]:
    """记录一次成功启动；timestamp 仅供测试注入固定时间。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    played_at = _now() if timestamp is None else max(0, _safe_int(timestamp, 0))
    with _LOCK:
        store = load_store(path)
        game = _ensure_game(store, target_id)
        game["last_played_at"] = max(_safe_int(game.get("last_played_at"), 0), played_at)
        game["updated_at"] = _now()
        _prune_games(store)
        save_store(path, store)
        return {"game_id": target_id, "last_played_at": int(game["last_played_at"])}
