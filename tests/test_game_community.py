"""本机游戏评论/点赞存储测试。"""

from __future__ import annotations

import json
import os

import pytest

from game_community import (
    MAX_COMMENT_TEXT,
    add_comment,
    delete_comment,
    get_game_community,
    react_game,
)


def _path(tmp_path):
    return str(tmp_path / "community.json")


def test_empty_community(tmp_path):
    data = get_game_community(_path(tmp_path), "g1")
    assert data["likes"] == 0
    assert data["dislikes"] == 0
    assert data["my_reaction"] == ""
    assert data["comments"] == []
    assert data["total_comments"] == 0


def test_reaction_toggle_and_switch(tmp_path):
    path = _path(tmp_path)
    data = react_game(path, "g1", "like")
    assert (data["likes"], data["dislikes"], data["my_reaction"]) == (1, 0, "like")
    data = react_game(path, "g1", "none")
    assert (data["likes"], data["dislikes"], data["my_reaction"]) == (0, 0, "")
    data = react_game(path, "g1", "dislike")
    assert (data["likes"], data["dislikes"], data["my_reaction"]) == (0, 1, "dislike")
    data = react_game(path, "g1", "like")
    assert (data["likes"], data["dislikes"], data["my_reaction"]) == (1, 0, "like")
    data = react_game(path, "g1", "none")
    assert (data["likes"], data["dislikes"], data["my_reaction"]) == (0, 0, "")


def test_comment_add_and_delete(tmp_path):
    path = _path(tmp_path)
    data = add_comment(path, "g1", "  很好玩  ", "我")
    assert data["total_comments"] == 1
    comment = data["comments"][0]
    assert comment["text"] == "很好玩"
    assert comment["mine"] is True

    deleted = delete_comment(path, "g1", comment["id"])
    assert deleted["total_comments"] == 0
    assert deleted["comments"] == []


def test_comment_is_trimmed_and_limited(tmp_path):
    path = _path(tmp_path)
    data = add_comment(path, "g1", "x" * (MAX_COMMENT_TEXT + 100))
    assert len(data["comments"][0]["text"]) == MAX_COMMENT_TEXT
    data = add_comment(path, "g1", "\x00\n\r  第二 条  ")
    assert data["comments"][0]["text"] == "第二 条"


def test_empty_comment_rejected(tmp_path):
    with pytest.raises(ValueError):
        add_comment(_path(tmp_path), "g1", "   ")


def test_delete_unknown_comment_rejected(tmp_path):
    with pytest.raises(ValueError):
        delete_comment(_path(tmp_path), "g1", "missing")


def test_store_persists_and_is_private(tmp_path):
    path = _path(tmp_path)
    react_game(path, "g1", "like")
    add_comment(path, "g1", "持久化")
    data = get_game_community(path, "g1")
    assert data["total_comments"] == 1
    assert data["likes"] == 1
    assert os.stat(path).st_mode & 0o777 == 0o600


def test_corrupt_store_falls_back_to_empty(tmp_path):
    path = tmp_path / "community.json"
    path.write_text("{not json", encoding="utf-8")
    data = get_game_community(str(path), "g1")
    assert data["comments"] == []
    data = react_game(str(path), "g1", "like")
    assert data["likes"] == 1
    assert json.loads(path.read_text(encoding="utf-8"))["games"]["g1"]["likes"] == 1
