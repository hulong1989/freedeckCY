"""本机游戏评论 / 点赞 / 点踩存储与离线待同步队列。

评论与反应默认保存在本机 state 目录（远端共享社区不可用时的回退）：
- 每个 game_id 一份记录：likes / dislikes / my_reaction / comments
- 只保留最近 200 条评论，text 最长 500 字符
- 文件 0600、原子替换；损坏时回退为空记录
- 根字段 device_id：共享社区的匿名设备标识（uuid4），首次使用时生成并持久化
- 根字段 pending：离线待同步队列（最多 100 条），远端恢复后由 TianyiService
  逐条 flush；评论队列项与 reaction 队列项分开记录。

评论字段在原有基础上新增：
- pending：本机离线写入、尚未同步到共享服务端
- likes / liked：共享评论的点赞数与当前设备是否已点赞（本机兜底时保留调用方传入值）
reaction 记录新增 reaction_pending：本机 reaction 是否仍在离线队列中。
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

MAX_COMMENTS_PER_GAME = 200
MAX_COMMENT_TEXT = 500
MAX_GAMES = 5000
MAX_RETURN_COMMENTS = 30
MAX_PENDING = 100
PENDING_DEDUPE_SECONDS = 30
STORE_VERSION = 1

REACTIONS = frozenset({"like", "dislike", "none"})
PENDING_TYPES = frozenset({"comment", "reaction"})

_LOCK = threading.RLock()
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_DEVICE_ID_RE = re.compile(r"^[0-9a-zA-Z_-]{8,64}$")


def _now() -> int:
    return int(time.time())


def _to_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except Exception:
        return default


def _clean_text(value: Any, limit: int = MAX_COMMENT_TEXT) -> str:
    text = _CONTROL_RE.sub("", str(value or ""))
    text = " ".join(text.replace("\r", " ").replace("\n", " ").split())
    return text[:limit].strip()


def _clean_game_id(value: Any) -> str:
    return str(value or "").strip()[:160]


def _empty_game() -> Dict[str, Any]:
    return {
        "likes": 0,
        "dislikes": 0,
        "my_reaction": "",
        "reaction_pending": False,
        "comments": [],
        "updated_at": 0,
    }


def _empty_store() -> Dict[str, Any]:
    return {"version": STORE_VERSION, "games": {}, "device_id": "", "pending": []}


def _normalize_device_id(value: Any) -> str:
    """只接受 uuid/短 token 形态，防止损坏文件把任意内容带进请求参数。"""
    text = str(value or "").strip()
    return text if _DEVICE_ID_RE.match(text) else ""


def _normalize_comment(raw: Any) -> Optional[Dict[str, Any]]:
    """归一化一条本机评论；非法项丢弃（返回 None）。"""
    if not isinstance(raw, dict):
        return None
    text = _clean_text(raw.get("text"))
    if not text:
        return None
    return {
        "id": str(raw.get("id") or uuid.uuid4().hex)[:64],
        "author": _clean_text(raw.get("author") or "我", 40) or "我",
        "text": text,
        "created_at": max(0, _to_int(raw.get("created_at"))),
        "mine": bool(raw.get("mine", True)),
        "pending": bool(raw.get("pending", False)),
        "likes": max(0, _to_int(raw.get("likes"))),
        "liked": bool(raw.get("liked", False)),
        # 内部字段：对应 pending 队列项的 id，用于删除本机评论时清理队列。
        "pending_id": str(raw.get("pending_id") or "")[:64],
    }


def _normalize_pending_entry(raw: Any) -> Optional[Dict[str, Any]]:
    """归一化一条离线队列项；非法项丢弃（返回 None）。"""
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("type") or "").strip().lower()
    if kind not in PENDING_TYPES:
        return None
    game_id = _clean_game_id(raw.get("game_id"))
    if not game_id:
        return None
    created_at = max(0, _to_int(raw.get("created_at")))
    entry: Dict[str, Any] = {
        "id": str(raw.get("id") or uuid.uuid4().hex)[:64],
        "type": kind,
        "game_id": game_id,
        "created_at": created_at,
    }
    if kind == "comment":
        text = _clean_text(raw.get("text"))
        if not text:
            return None
        entry["text"] = text
        entry["author"] = _clean_text(raw.get("author") or "匿名玩家", 40) or "匿名玩家"
    else:
        reaction = str(raw.get("reaction") or "").strip().lower()
        if reaction not in REACTIONS:
            return None
        entry["reaction"] = reaction
    return entry


def _pending_signature(entry: Dict[str, Any]) -> tuple:
    """队列去重键：同 game + type + text/reaction。"""
    value = entry.get("text") if entry.get("type") == "comment" else entry.get("reaction")
    return (entry.get("game_id"), entry.get("type"), value)


def _append_pending(store: Dict[str, Any], raw_entry: Any) -> Dict[str, Any]:
    """把队列项追加进 store（调用方负责 save_store）；30 秒内同签名去重。"""
    entry = _normalize_pending_entry(raw_entry)
    if entry is None:
        raise ValueError("pending entry 无效")
    pending = store.get("pending")
    if not isinstance(pending, list):
        pending = []
        store["pending"] = pending
    signature = _pending_signature(entry)
    created_at = int(entry.get("created_at") or 0)
    for existing in pending:
        if not isinstance(existing, dict):
            continue
        if _pending_signature(existing) != signature:
            continue
        if abs(_to_int(existing.get("created_at")) - created_at) <= PENDING_DEDUPE_SECONDS:
            return existing
    pending.append(entry)
    if len(pending) > MAX_PENDING:
        del pending[: len(pending) - MAX_PENDING]
    return entry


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
            normalized = _normalize_comment(item)
            if normalized is not None:
                comments.append(normalized)
        reaction = str(raw.get("my_reaction") or "").strip().lower()
        if reaction not in {"like", "dislike"}:
            reaction = ""
        games[str(game_id)] = {
            "likes": max(0, _to_int(raw.get("likes"))),
            "dislikes": max(0, _to_int(raw.get("dislikes"))),
            "my_reaction": reaction,
            "reaction_pending": bool(raw.get("reaction_pending", False)),
            "comments": comments,
            "updated_at": max(0, _to_int(raw.get("updated_at"))),
        }
    pending: List[Dict[str, Any]] = []
    for item in list(data.get("pending") or []):
        normalized_entry = _normalize_pending_entry(item)
        if normalized_entry is not None:
            pending.append(normalized_entry)
    return {
        "version": STORE_VERSION,
        "games": games,
        "device_id": _normalize_device_id(data.get("device_id")),
        "pending": pending[-MAX_PENDING:],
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
    comments = [item for item in list(game.get("comments") or []) if isinstance(item, dict)]
    # pending 评论与本机评论一样按 created_at 时间顺序展示。
    ordered = sorted(comments, key=lambda item: max(0, _to_int(item.get("created_at"))))
    total = len(ordered)
    latest = [
        {
            "id": str(item.get("id") or ""),
            "author": str(item.get("author") or "我"),
            "text": str(item.get("text") or ""),
            "created_at": int(item.get("created_at") or 0),
            "mine": bool(item.get("mine", True)),
            "pending": bool(item.get("pending", False)),
            "likes": max(0, _to_int(item.get("likes"))),
            "liked": bool(item.get("liked", False)),
        }
        for item in ordered[-MAX_RETURN_COMMENTS:][::-1]
    ]
    return {
        "game_id": game_id,
        "likes": max(0, int(game.get("likes") or 0)),
        "dislikes": max(0, int(game.get("dislikes") or 0)),
        "my_reaction": str(game.get("my_reaction") or ""),
        "reaction_pending": bool(game.get("reaction_pending", False)),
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


def react_game(path: str, game_id: str, reaction: str, pending: bool = False) -> Dict[str, Any]:
    """更新本机 reaction；pending=True 时同时写入离线队列。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    target_reaction = str(reaction or "").strip().lower()
    if target_reaction not in REACTIONS:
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
        existing = store.get("pending")
        if pending:
            # 同一游戏的 reaction 只保留最新一条：离线反复切换后按旧顺序回放会得到错误状态。
            if isinstance(existing, list):
                store["pending"] = [
                    item
                    for item in existing
                    if not (
                        isinstance(item, dict)
                        and item.get("type") == "reaction"
                        and str(item.get("game_id") or "") == target_id
                    )
                ]
            _append_pending(
                store,
                {
                    "type": "reaction",
                    "game_id": target_id,
                    "reaction": target_reaction,
                    "created_at": _now(),
                },
            )
        elif isinstance(existing, list) and existing:
            # 已同步到远端：清掉该游戏遗留的 reaction 队列项，避免以后回放覆盖新状态。
            store["pending"] = [
                item
                for item in existing
                if not (
                    isinstance(item, dict)
                    and item.get("type") == "reaction"
                    and str(item.get("game_id") or "") == target_id
                )
            ]
        game["reaction_pending"] = bool(pending)
        game["updated_at"] = _now()
        _prune_games(store)
        save_store(path, store)
        return _public_game(target_id, game)


def add_comment(
    path: str,
    game_id: str,
    text: str,
    author: str = "我",
    pending: bool = False,
) -> Dict[str, Any]:
    """新增本机评论；pending=True 时同时写入离线队列并在评论上保留 pending 标记。"""
    # 兼容 add_comment(path, game_id, text, True) 这种把 pending 当第 4 个位置参数的调用。
    if isinstance(author, bool):
        pending = bool(author)
        author = "我"
    target_id = _clean_game_id(game_id)
    if not target_id:
        raise ValueError("game_id is empty")
    clean = _clean_text(text)
    if not clean:
        raise ValueError("评论不能为空")
    clean_author = _clean_text(author or "我", 40) or "我"
    with _LOCK:
        store = load_store(path)
        game = _game_or_empty(store, target_id)
        pending_id = ""
        if pending:
            entry = _append_pending(
                store,
                {
                    "type": "comment",
                    "game_id": target_id,
                    "text": clean,
                    "author": clean_author,
                    "created_at": _now(),
                },
            )
            pending_id = str(entry.get("id") or "")
        comments = list(game.get("comments") or [])
        comments.append({
            "id": uuid.uuid4().hex,
            "author": clean_author,
            "text": clean,
            "created_at": _now(),
            "mine": True,
            "pending": bool(pending),
            "likes": 0,
            "liked": False,
            "pending_id": pending_id,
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
        removed: Optional[Dict[str, Any]] = None
        remaining: List[Dict[str, Any]] = []
        for item in comments:
            if (
                removed is None
                and str(item.get("id") or "") == target_comment
                and bool(item.get("mine", True))
            ):
                removed = item
                continue
            remaining.append(item)
        if removed is None:
            raise ValueError("评论不存在或无权删除")
        game["comments"] = remaining
        # 删除本机 pending 评论时同步移除离线队列项，避免远端恢复后把它补发上去。
        pending = store.get("pending")
        if isinstance(pending, list) and pending:
            pending_id = str(removed.get("pending_id") or "")
            removed_text = str(removed.get("text") or "")
            still_referenced = {
                str(item.get("pending_id") or "")
                for item in remaining
                if isinstance(item, dict) and bool(item.get("pending", False))
            }
            same_text_still_pending = any(
                isinstance(item, dict)
                and bool(item.get("pending", False))
                and not str(item.get("pending_id") or "")
                and str(item.get("text") or "") == removed_text
                for item in remaining
            )

            def _keep_pending(item: Any) -> bool:
                if not isinstance(item, dict):
                    return True
                if item.get("type") != "comment" or str(item.get("game_id") or "") != target_id:
                    return True
                # 同一队列项可能被 30 秒内去重的多条本机评论共享，仍有引用时保留。
                if pending_id:
                    return str(item.get("id") or "") != pending_id or pending_id in still_referenced
                return str(item.get("text") or "") != removed_text or same_text_still_pending

            store["pending"] = [item for item in pending if _keep_pending(item)]
        game["updated_at"] = _now()
        save_store(path, store)
        return _public_game(target_id, game)


# ---------------------------------------------------------------------------
# 离线待同步队列
# ---------------------------------------------------------------------------


def enqueue_pending(path: str, entry: Any) -> Dict[str, Any]:
    """追加一条离线队列项（同 game+type+text/reaction 30 秒内去重）。"""
    with _LOCK:
        store = load_store(path)
        stored = _append_pending(store, entry)
        save_store(path, store)
        return dict(stored)


def list_pending(path: str, game_id: Optional[str] = None) -> List[Dict[str, Any]]:
    """按入队顺序返回离线队列项；game_id 为空时返回全部。"""
    target = _clean_game_id(game_id) if game_id else ""
    store = load_store(path)
    entries: List[Dict[str, Any]] = []
    for item in store.get("pending") or []:
        if not isinstance(item, dict):
            continue
        if target and str(item.get("game_id") or "") != target:
            continue
        entries.append(dict(item))
    return entries


def remove_pending(path: str, pending_id: str) -> bool:
    """移除指定队列项；不存在时返回 False。"""
    target = str(pending_id or "").strip()
    if not target:
        return False
    with _LOCK:
        store = load_store(path)
        pending = store.get("pending")
        if not isinstance(pending, list) or not pending:
            return False
        remaining = [item for item in pending if str((item or {}).get("id") or "") != target]
        if len(remaining) == len(pending):
            return False
        store["pending"] = remaining
        save_store(path, store)
        return True


def get_pending_count(path: str) -> int:
    """返回离线队列总条数。"""
    store = load_store(path)
    return len([item for item in (store.get("pending") or []) if isinstance(item, dict)])


def mark_comment_synced(path: str, pending_id: str = "", comment_id: str = "") -> int:
    """把已同步到远端的本机 pending 评论标记为 pending=False；返回更新条数。"""
    target_pending = str(pending_id or "").strip()
    target_comment = str(comment_id or "").strip()
    if not target_pending and not target_comment:
        return 0
    with _LOCK:
        store = load_store(path)
        updated = 0
        games = store.get("games")
        if not isinstance(games, dict):
            return 0
        for game in games.values():
            if not isinstance(game, dict):
                continue
            for item in game.get("comments") or []:
                if not isinstance(item, dict) or not bool(item.get("pending", False)):
                    continue
                if target_pending:
                    matched = str(item.get("pending_id") or "") == target_pending
                else:
                    matched = str(item.get("id") or "") == target_comment
                if not matched:
                    continue
                item["pending"] = False
                item["pending_id"] = ""
                updated += 1
        if updated:
            save_store(path, store)
        return updated


def mark_reaction_synced(path: str, game_id: str) -> bool:
    """把已同步到远端的本机 reaction 标记为不再 pending。"""
    target_id = _clean_game_id(game_id)
    if not target_id:
        return False
    with _LOCK:
        store = load_store(path)
        game = store.get("games", {}).get(target_id)
        if not isinstance(game, dict) or not bool(game.get("reaction_pending", False)):
            return False
        game["reaction_pending"] = False
        save_store(path, store)
        return True
