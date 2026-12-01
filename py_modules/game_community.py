"""本机游戏评论 / 点赞 / 点踩存储。

评论与反应默认保存在本机 state 目录（远端共享社区不可用时的回退）：
- 每个 game_id 一份记录：likes / dislikes / my_reaction / comments
- 只保留最近 200 条评论，text 最长 500 字符
- 文件 0600、原子替换；损坏时回退为空记录
- 根字段 device_id：共享社区的匿名设备标识（uuid4），首次使用时生成并持久化
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List

MAX_COMMENTS_PER_GAME = 200
MAX_COMMENT_TEXT = 500
MAX_GAMES = 5000
MAX_RETURN_COMMENTS = 30
STORE_VERSION = 1

_LOCK = threading.RLock()
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DEVICE_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{8,64}$")


def _now() -> int:
    return int(time.time())


def _clean_text(value: Any, limit: int = MAX_COMMENT_TEXT) -> str:
    text = _CONTROL_RE.sub("", str(value or ""))
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    return text[:limit].strip()


def _clean_game_id(value: Any) -> str:
    return str(value or "").strip()[:160]


def _empty_game() -> Dict[str, Any]:
    return {"likes": 0, "dislikes": 0, "my_reaction": "", "comments": [], "updated_at": 0}


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "games": {}, "device_id": ""}


def _normalize_device_id(value: Any) -> str:
    """只接受 uuid/短 token 形态，防止损坏文件把任意内容带进请求参数。"""
    text = str(value or "").strip()
    return text if _DEVICE_ID_RE.match(text) else ""


def load_store(path: str) -> Dict[str, Any]:
    """读取存储；不存在/损坏返回空 store。"""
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
    games: Dict[str, Any] = {}
    for game_id, raw in list(data["games"].items())[:MAX_GAMES]:
        if not isinstance(raw, dict):
            continue
        comments: List[Dict[str, Any]] = []
        for item in list(raw.get("comments") or [])[-MAX_COMMENTS_PER_GAME:]:
            if not isinstance(item, dict):
                continue
            text = _clean_text(item.get("text"))
            if not text:
                continue
            comments.append({
                "id": str(item.get("id") or uuid.uuid4().hex)[:64],
                "author": _clean_text(item.get("author") or "我", 40),
                "text": text,
                "created_at": max(0, int(item.get("created_at") or 0)),
                "mine": bool(item.get("mine", True)),
            })
        reaction = str(raw.get("my_reaction") or "").strip().lower()
        if reaction not in {"like", "dislike"}:
            reaction = ""
        games[str(game_id)] = {
            "likes": max(0, int(raw.get("likes") or 0)),
            "dislikes": max(0, int(raw.get("dislikes") or 0)),
            "my_reaction": reaction,
            "comments": comments,
            "updated_at": max(0, int(raw.get("updated_at") or 0)),
        }
    return {
        "version": STORE_VERSION,
        "games": games,
        "device_id": _normalize_device_id(data.get("device_id")),
    }


def get_device_id(path: str) -> str:
    """返回持久化的匿名设备 ID；不存在/损坏时生成 uuid4 并写回。"""
    with _LOCK:
        store = load_store(path)
        device_id = _normalize_device_id(store.get("device_id"))
        if device_id:
            return device_id
        device_id = str(uuid.uuid4())
        store["device_id"] = device_id
        save_store(path, store)
        return device_id


def save_store(path: str, data: Dict[str, Any]) -> None:
    """原子写入 0600 文件。"""
    target = os.path.realpath(os.path.expanduser(str(path or "")))
    if not target:
        raise ValueError("community store path is empty")
    directory = os.path.dirname(target)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    fd, temp_path = tempfile.mkstemp(prefix=".community_", suffix=".json", dir=directory)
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


def _game_or_empty(store: Dict[str, Any], game_id: str) -> Dict[str, Any]:
    games = store.setdefault("games", {})
    game = games.get(game_id)
    if not isinstance(game, dict):
        game = _empty_game()
        games[game_id] = game
    return game


def _prune_games(store: Dict[str, Any]) -> None:
    games = store.get("games")
    if not isinstance(games, dict) or len(games) <= MAX_GAMES:
        return
    ordered = sorted(
        games.items(),
        key=lambda pair: int((pair[1] or {}).get("updated_at") or 0) if isinstance(pair[1], dict) else 0,
    )
    for game_id, _ in ordered[: max(0, len(games) - MAX_GAMES)]:
        games.pop(game_id, None)


def _public_game(game_id: str, game: Dict[str, Any]) -> Dict[str, Any]:
    comments = list(game.get("comments") or [])
    total = len(comments)
    latest = [
        {
            "id": str(item.get("id") or ""),
            "author": str(item.get("author") or "我"),
            "text": str(item.get("text") or ""),
            "created_at": int(item.get("created_at") or 0),
            "mine": bool(item.get("mine", True)),
        }
        for item in comments[-MAX_RETURN_COMMENTS:][::-1]
    ]
    return {
        "game_id": game_id,
        "likes": max(0, int(game.get("likes") or 0)),
        "dislikes": max(0, int(game.get("dislikes") or 0)),
        "my_reaction": str(game.get("my_reaction") or ""),
        "comments": latest,
        "total_comments": total,
    }


def get_game_community(path: str, game_id: str) -> Dict[str, Any]:
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    with _LOCK:
        store = load_store(path)
        game = store.get("games", {}).get(target_id)
        if not isinstance(game, dict):
            game = _empty_game()
        return _public_game(target_id, game)


def react_game(path: str, game_id: str, reaction: str) -> Dict[str, Any]:
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    target_reaction = str(reaction or "").strip().lower()
    if target_reaction not in {"like", "dislike", "none"}:
        raise ValueError("reaction must be like/dislike/none")
    with _LOCK:
        store = load_store(path)
        game = _game_or_empty(store, target_id)
        previous = str(game.get("my_reaction") or "")
        if previous == "like":
            game["likes"] = max(0, int(game.get("likes") or 0) - 1)
        elif previous == "dislike":
            game["dislikes"] = max(0, int(game.get("dislikes") or 0) - 1)
        if target_reaction == "like":
            game["likes"] = int(game.get("likes") or 0) + 1
        elif target_reaction == "dislike":
            game["dislikes"] = int(game.get("dislikes") or 0) + 1
        game["my_reaction"] = "" if target_reaction == "none" else target_reaction
        game["updated_at"] = _now()
        _prune_games(store)
        save_store(path, store)
        return _public_game(target_id, game)


def add_comment(path: str, game_id: str, text: str, author: str = "我") -> Dict[str, Any]:
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    clean = _clean_text(text)
    if not clean:
        raise ValueError("评论不能为空")
    with _LOCK:
        store = load_store(path)
        game = _game_or_empty(store, target_id)
        comments = list(game.get("comments") or [])
        comments.append({
            "id": uuid.uuid4().hex,
            "author": _clean_text(author or "我", 40) or "我",
            "text": clean,
            "created_at": _now(),
            "mine": True,
        })
        game["comments"] = comments[-MAX_COMMENTS_PER_GAME:]
        game["updated_at"] = _now()
        _prune_games(store)
        save_store(path, store)
        return _public_game(target_id, game)


def delete_comment(path: str, game_id: str, comment_id: str) -> Dict[str, Any]:
    target_id = _clean_game_id(game_id)
    target_comment = str(comment_id or "").strip()
    if not target_id or not target_comment:
        raise ValueError("game_id/comment_id is empty")
    with _LOCK:
        store = load_store(path)
        game = _game_or_empty(store, target_id)
        comments = [item for item in list(game.get("comments") or []) if isinstance(item, dict)]
        remaining = [
            item for item in comments
            if not (str(item.get("id") or "") == target_comment and bool(item.get("mine", True)))
        ]
        if len(remaining) == len(comments):
            raise ValueError("评论不存在或无权删除")
        game["comments"] = remaining
        game["updated_at"] = _now()
        save_store(path, store)
        return _public_game(target_id, game)
