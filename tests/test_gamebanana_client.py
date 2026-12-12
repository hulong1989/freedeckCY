"""gamebanana_client 单元测试（全部离线：假 aiohttp session，不联网）。

覆盖：

- search_games：搜索结果归一化、分页 / 下一页、页码与查询参数、UA；
- match_game：精确匹配、缩写、别名、包含 / token 兜底、无匹配、缓存；
- list_mods：Subfeed 浏览分页；关键词改用带游戏上下文的全局搜索、
  游戏 ID 过滤、NSFW 默认过滤 / 显式放开、越界页 404 返回空页；
- get_mod / get_files：详情字段（名称 / 作者 / 描述 / 截图 / 下载量 / 更新时间）
  与文件列表归一化、NSFW 拒绝 / 放开、404、坏 JSON；
- choose_file / resolve_download：clean / 归档 / 体积 / 后缀优先级、显式文件、
  无文件、下载地址回退；
- 错误：429 / 5xx 重试、重试耗尽、网络异常、非法 ID / 页码；
- SSRF：API 域名、下载 / 图片地址只允许 gamebanana.com 及其子域。
"""

from __future__ import annotations

import asyncio

import aiohttp
import pytest

import gamebanana_client as gb


# ---------------------------------------------------------------------------
# 假 aiohttp
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, *, status=200, payload=None, json_error=None, headers=None):
        self.status = status
        self.payload = payload
        self.json_error = json_error
        self.headers = dict(headers or {})

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def json(self, *args, **kwargs):
        if self.json_error is not None:
            raise self.json_error
        return self.payload


def _as_response(item):
    """把「响应描述 dict」或「JSON 返回体」转成 _FakeResponse。"""
    if isinstance(item, _FakeResponse):
        return item
    if isinstance(item, dict) and (set(item) & {"status", "payload", "json_error"}):
        return _FakeResponse(**item)
    return _FakeResponse(payload=item)


class _FakeSession:
    def __init__(self, responses=(), raise_error=None):
        self._responses = [_as_response(item) for item in responses]
        self._raise_error = raise_error
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def get(self, url, **kwargs):
        self.requests.append((str(url), dict(kwargs)))
        if self._raise_error is not None:
            raise self._raise_error
        if not self._responses:
            raise AssertionError(f"意外的 HTTP 请求：{url}")
        return self._responses.pop(0)


class _SessionSpy:
    """记录 ClientSession 构造参数的工厂（用于断言 User-Agent）。"""

    def __init__(self, responses, *, raise_error=None):
        self.session = _FakeSession(responses, raise_error=raise_error)
        self.calls = []

    def __call__(self, *args, **kwargs):
        self.calls.append(dict(kwargs))
        return self.session


@pytest.fixture(autouse=True)
def _isolate_cache():
    gb.clear_cache()
    yield
    gb.clear_cache()


@pytest.fixture()
def patch_http(monkeypatch):
    """替换 aiohttp.ClientSession；返回 (session, spy)。"""

    def _patch(*responses, raise_error=None):
        spy = _SessionSpy(list(responses), raise_error=raise_error)
        monkeypatch.setattr(gb.aiohttp, "ClientSession", spy)
        monkeypatch.setattr(gb, "RETRY_BASE_DELAY_SECONDS", 0)
        return spy.session, spy

    return _patch


# ---------------------------------------------------------------------------
# 假 payload
# ---------------------------------------------------------------------------


def _list_payload(records, *, total=None, complete=True, perpage=15):
    return {
        "_aMetadata": {
            "_nRecordCount": total if total is not None else len(records),
            "_nPerpage": perpage,
            "_bIsComplete": complete,
        },
        "_aRecords": records,
    }


def _game_raw(game_id=20948, name="Deadlock", **overrides):
    payload = {
        "_idRow": game_id,
        "_sModelName": "Game",
        "_sName": name,
        "_sAbbreviation": "DL",
        "_sProfileUrl": f"https://gamebanana.com/games/{game_id}",
        "_aPreviewMedia": {
            "_aImages": [
                {
                    "_sType": "icon",
                    "_sUrl": (
                        "https://images.gamebanana.com/img/ico/games/6abe8b273abb4.png"
                    )
                },
                {
                    "_sType": "banner",
                    "_sUrl": (
                        "https://images.gamebanana.com/img/banners/games/68d5c2e830fd4.jpg"
                    )
                },
            ]
        },
    }
    payload.update(overrides)
    return payload


def _mod_raw(mod_id=753280, name="Shiv Full Rage", **overrides):
    payload = {
        "_idRow": mod_id,
        "_sModelName": "Mod",
        "_sName": name,
        "_sProfileUrl": f"https://gamebanana.com/mods/{mod_id}",
        "_tsDateModified": 1797052526,
        "_bHasFiles": True,
        "_sVersion": "2.0",
        "_aPreviewMedia": {
            "_aImages": [
                {
                    "_sType": "screenshot",
                    "_sBaseUrl": "https://images.gamebanana.com/img/ss/mods",
                    "_sFile": "6b199c5ee9274.jpg",
                    "_sFile220": "220-90_6b199c5ee9274.jpg",
                    "_sFile100": "100-90_6b199c5ee9274.jpg",
                    "_sFile800": "800-90_6b199c5ee9274.jpg",
                }
            ]
        },
        "_aSubmitter": {"_idRow": 4946796, "_sName": "set7"},
        "_aGame": {"_idRow": 20948, "_sName": "Deadlock"},
        "_aRootCategory": {"_sName": "Skins"},
        "_aSubCategory": {"_sName": "Shiv"},
        "_nLikeCount": 15,
        "_nViewCount": 2900,
    }
    payload.update(overrides)
    return payload


def _file_raw(file_id=1930772, filename="shiv_full_song.zip", **overrides):
    payload = {
        "_idRow": file_id,
        "_sFile": filename,
        "_nFilesize": 7390909,
        "_tsDateAdded": 1797007746,
        "_nDownloadCount": 194,
        "_sDownloadUrl": f"https://gamebanana.com/dl/{file_id}",
        "_sAnalysisState": "done",
        "_sAnalysisResult": "ok",
        "_sAvState": "done",
        "_sAvResult": "clean",
        "_bIsArchived": False,
        "_bHasContents": True,
    }
    payload.update(overrides)
    return payload


def _detail_raw(**overrides):
    payload = {
        # 真实详情接口不返回 _idRow（ID 来自请求路径），这里保持一致。
        "_sName": "Shiv Full Rage",
        "_sText": "[b]Shiv[/b] rage music.\\n[b]Cover art[/b] by taffytha",
        "_tsDateModified": 1797052526,
        "_sVersion": "2.0",
        "_nDownloadCount": 9409,
        "_bIsNsfw": False,
        "_aSubmitter": {"_idRow": 4946796, "_sName": "set7"},
        "_aGame": {
            "_idRow": 20948,
            "_sName": "Deadlock",
            "_sAbbreviation": "DL",
            "_sIconUrl": "https://images.gamebanana.com/img/ico/games/6abe8b273abb4.png",
        },
        "_aCategory": {"_idRow": 33323, "_sName": "Shiv"},
        "_aPreviewMedia": {
            "_aImages": [
                {
                    "_sType": "screenshot",
                    "_sBaseUrl": "https://images.gamebanana.com/img/ss/mods",
                    "_sFile": "6b199c5ee9274.jpg",
                    "_sFile800": "800-90_6b199c5ee9274.jpg",
                }
            ]
        },
        "_aFiles": [_file_raw()],
    }
    payload.update(overrides)
    return payload


# ---------------------------------------------------------------------------
# search_games
# ---------------------------------------------------------------------------


def test_search_games_normalizes_and_builds_next_page(patch_http):
    session, spy = patch_http(
        _list_payload([_game_raw()], total=2, complete=False),
    )
    result = asyncio.run(gb.search_games(" Deadlock ", page=1))
    assert result["total"] == 2
    assert result["page"] == 1
    assert result["page_size"] == 15
    assert result["next"] == 2
    assert result["query"] == "Deadlock"
    game = result["results"][0]
    assert game["id"] == 20948
    assert game["name"] == "Deadlock"
    assert game["abbreviation"] == "DL"
    assert game["profile_url"] == "https://gamebanana.com/games/20948"
    assert game["icon"].startswith("https://images.gamebanana.com/")
    request_url = session.requests[0][0]
    assert request_url.startswith("https://gamebanana.com/apiv11/Util/Search/Results?")
    assert "_sSearchString=Deadlock" in request_url
    assert "_sModelName=Game" in request_url
    assert "_nPage=1" in request_url
    headers = spy.calls[0].get("headers") or {}
    assert "freedeckCY" in headers.get("User-Agent", "")
    assert headers.get("Accept") == "application/json"


def test_search_games_complete_has_no_next(patch_http):
    patch_http(_list_payload([_game_raw()], total=1, complete=True))
    result = asyncio.run(gb.search_games("Deadlock"))
    assert result["next"] is None


def test_search_games_skips_invalid_records(patch_http):
    patch_http(_list_payload([{"_sName": "no id"}, _game_raw()]))
    result = asyncio.run(gb.search_games("Deadlock"))
    assert [game["id"] for game in result["results"]] == [20948]


def test_search_games_invalid_json_raises(patch_http):
    patch_http({"status": 200, "json_error": ValueError("bad json")})
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.search_games("Deadlock"))
    assert "无法解析" in str(excinfo.value)


def test_search_games_rejects_page_above_cap(patch_http):
    patch_http()
    with pytest.raises(gb.GameBananaError):
        asyncio.run(gb.search_games("Deadlock", page=gb.MAX_SEARCH_PAGE + 1))


# ---------------------------------------------------------------------------
# match_game
# ---------------------------------------------------------------------------


def _game_search_payload(*records):
    """模拟 search_games 的公开返回（match_game 消费的是归一化后的游戏）。"""
    return {"results": [gb._normalize_game(record) for record in records]}


def _patch_search_games(monkeypatch, payload, calls=None):
    async def _fake(query, page=1):
        if calls is not None:
            calls.append((query, page))
        return payload

    monkeypatch.setattr(gb, "search_games", _fake)


def test_match_game_exact_match(monkeypatch):
    calls = []
    _patch_search_games(
        monkeypatch,
        _game_search_payload(
            _game_raw(name="Hades II", _idRow=23434, _sAbbreviation="HDII")
        ),
        calls,
    )
    matched = asyncio.run(gb.match_game("Hades II"))
    assert matched["id"] == 23434
    assert matched["name"] == "Hades II"
    assert calls == [("Hades II", 1)]


def test_match_game_prefers_exact_over_first_candidate(monkeypatch):
    _patch_search_games(
        monkeypatch,
        _game_search_payload(
            _game_raw(_idRow=1, _sName="Hades II Soundtrack"),
            _game_raw(_idRow=23434, _sName="Hades II", _sAbbreviation="HDII"),
        ),
    )
    matched = asyncio.run(gb.match_game("Hades II"))
    assert matched["id"] == 23434


def test_match_game_uses_alias_for_chinese_title(monkeypatch):
    calls = []
    _patch_search_games(
        monkeypatch,
        _game_search_payload(
            _game_raw(_idRow=23434, _sName="Hades II", _sAbbreviation="HDII")
        ),
        calls,
    )
    matched = asyncio.run(gb.match_game("哈迪斯2"))
    assert matched["id"] == 23434
    assert calls == [("Hades II", 1)]


def test_match_game_returns_empty_when_no_match(monkeypatch):
    _patch_search_games(monkeypatch, _game_search_payload(_game_raw(_sName="Deadlock")))
    assert asyncio.run(gb.match_game("Stardew Valley")) == {}
    assert asyncio.run(gb.match_game("")) == {}


def test_match_game_caches_result(monkeypatch):
    calls = []
    _patch_search_games(monkeypatch, _game_search_payload(_game_raw()), calls)
    first = asyncio.run(gb.match_game("Deadlock"))
    second = asyncio.run(gb.match_game("Deadlock"))
    assert first == second
    assert len(calls) == 1


def test_match_game_retries_other_variant(monkeypatch):
    calls = []

    async def _fake(query, page=1):
        calls.append(query)
        if query == "My Favorite":
            return {"results": []}
        return _game_search_payload(_game_raw())

    monkeypatch.setattr(gb, "search_games", _fake)
    matched = asyncio.run(gb.match_game("Deadlock/My Favorite"))
    assert matched["id"] == 20948
    assert calls == ["My Favorite", "Deadlock"]


# ---------------------------------------------------------------------------
# list_mods
# ---------------------------------------------------------------------------


def test_list_mods_subfeed_normalizes_and_paginates(patch_http):
    session, _ = patch_http(
        _list_payload([_mod_raw()], total=14804, complete=False)
    )
    result = asyncio.run(gb.list_mods(20948, page=1))
    assert result["total"] == 14804
    assert result["page"] == 1
    assert result["page_size"] == 15
    assert result["next"] == 2
    item = result["results"][0]
    assert item["id"] == 753280
    assert item["name"] == "Shiv Full Rage"
    assert item["game_id"] == 20948
    assert item["game_name"] == "Deadlock"
    assert item["author"] == "set7"
    assert item["category"] == "Shiv"
    assert item["root_category"] == "Skins"
    assert item["updated"] == "2026-12-12T05:15:26Z"
    assert item["likes"] == 15
    assert item["views"] == 2900
    assert item["nsfw"] is False
    assert item["icon"].startswith("https://images.gamebanana.com/")
    assert item["page_url"] == "https://gamebanana.com/mods/753280"
    request_url = session.requests[0][0]
    assert request_url == (
        "https://gamebanana.com/apiv11/Game/20948/Subfeed?_nPage=1&_sSort=default"
    )


def test_list_mods_query_uses_game_context_search(patch_http):
    foreign = _mod_raw(_idRow=999, _sName="Other game mod", _aGame={"_idRow": 8720, "_sName": "Hades"})
    session, _ = patch_http(
        _list_payload([_mod_raw(), foreign], total=178, complete=False)
    )
    result = asyncio.run(gb.list_mods(20948, page=2, query=" shiv "))
    assert result["query"] == "shiv"
    assert result["page"] == 2
    assert result["next"] == 3
    assert [item["id"] for item in result["results"]] == [753280]
    request_url = session.requests[0][0]
    assert request_url.startswith("https://gamebanana.com/apiv11/Util/Search/Results?")
    assert "_sSearchString=shiv" in request_url
    assert "_sModelName=Mod" in request_url
    assert "_idGameRow=20948" in request_url
    assert "_nPage=2" in request_url


def test_list_mods_filters_nsfw_by_default(patch_http):
    patch_http(
        _list_payload(
            [
                _mod_raw(_idRow=1, _sName="Safe mod"),
                _mod_raw(_idRow=2, _sName="NSFW mod", _bIsNsfw=True),
            ]
        )
    )
    result = asyncio.run(gb.list_mods(20948))
    assert [item["id"] for item in result["results"]] == [1]

    patch_http(
        _list_payload(
            [
                _mod_raw(_idRow=1, _sName="Safe mod"),
                _mod_raw(_idRow=2, _sName="NSFW mod", _bIsNsfw=True),
            ]
        )
    )
    result = asyncio.run(gb.list_mods(20948, include_nsfw=True))
    assert [item["id"] for item in result["results"]] == [1, 2]


def test_list_mods_out_of_range_page_returns_empty(patch_http):
    patch_http({"status": 404, "payload": {"detail": "Not found"}})
    result = asyncio.run(gb.list_mods(20948, page=49))
    assert result["total"] == 0
    assert result["results"] == []
    assert result["next"] is None


def test_list_mods_retries_5xx_then_succeeds(patch_http):
    session, _ = patch_http(
        {"status": 503, "payload": {}},
        {"status": 500, "payload": {}},
        _list_payload([_mod_raw()], total=1),
    )
    result = asyncio.run(gb.list_mods(20948))
    assert result["total"] == 1
    assert len(session.requests) == 3


def test_list_mods_429_exhausts_retries(patch_http):
    session, _ = patch_http(
        {"status": 429, "payload": {}},
        {"status": 429, "payload": {}},
        {"status": 429, "payload": {}},
    )
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.list_mods(20948))
    assert excinfo.value.status == 429
    assert "429" in str(excinfo.value)
    assert len(session.requests) == gb.MAX_RETRIES + 1


def test_list_mods_network_error_is_wrapped(patch_http):
    patch_http(raise_error=aiohttp.ClientError("boom"))
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.list_mods(20948))
    assert "网络" in str(excinfo.value)


def test_list_mods_rejects_invalid_game_id_and_page(patch_http):
    patch_http()
    with pytest.raises(gb.GameBananaError):
        asyncio.run(gb.list_mods("../evil"))
    with pytest.raises(gb.GameBananaError):
        asyncio.run(gb.list_mods(20948, page=gb.MAX_SEARCH_PAGE + 1))
    assert gb.MAX_SEARCH_PAGE >= 2


# ---------------------------------------------------------------------------
# get_mod / get_files
# ---------------------------------------------------------------------------


def test_get_mod_normalizes_detail_and_files(patch_http):
    session, _ = patch_http(_detail_raw())
    detail = asyncio.run(gb.get_mod(753280))
    assert detail["id"] == 753280
    assert detail["name"] == "Shiv Full Rage"
    assert detail["author"] == "set7"
    assert detail["category"] == "Shiv"
    assert detail["downloads"] == 9409
    assert detail["updated"] == "2026-12-12T05:15:26Z"
    assert detail["nsfw"] is False
    assert detail["game"]["id"] == 20948
    assert detail["game"]["name"] == "Deadlock"
    assert detail["files_count"] == 1
    assert detail["images"]
    # BBCode 被清洗成纯文本。
    assert detail["description"].startswith("Shiv rage music.")
    file_item = detail["files"][0]
    assert file_item["file_id"] == 1930772
    assert file_item["filename"] == "shiv_full_song.zip"
    assert file_item["size_bytes"] == 7390909
    assert file_item["download_url"] == "https://gamebanana.com/dl/1930772"
    assert file_item["analysis_clean"] is True
    assert file_item["archived"] is False
    assert file_item["supported"] is True
    request_url = session.requests[0][0]
    assert request_url.startswith("https://gamebanana.com/apiv11/Mod/753280?")
    assert "_csvProperties=" in request_url
    for prop in ("_aFiles", "_aGame", "_aCategory", "_aPreviewMedia"):
        assert prop in request_url


def test_get_files_returns_list(patch_http):
    patch_http(_detail_raw(_aFiles=[_file_raw(), _file_raw(_idRow=1930000, _sFile="old.7z")]))
    files = asyncio.run(gb.get_files(753280))
    assert [item["file_id"] for item in files] == [1930772, 1930000]


def test_get_mod_rejects_nsfw_by_default_but_allows_explicit(patch_http):
    patch_http(_detail_raw(_bIsNsfw=True))
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.get_mod(753280))
    assert "NSFW" in str(excinfo.value)

    patch_http(_detail_raw(_bIsNsfw=True))
    detail = asyncio.run(gb.get_mod(753280, include_nsfw=True))
    assert detail["nsfw"] is True


def test_get_mod_404_raises(patch_http):
    patch_http({"status": 404, "payload": {"detail": "Not found"}})
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.get_mod(1))
    assert excinfo.value.status == 404
    assert "404" in str(excinfo.value)


def test_get_mod_bad_payload_shape_raises(patch_http):
    patch_http([{"unexpected": "list"}])
    with pytest.raises(gb.GameBananaError):
        asyncio.run(gb.get_mod(753280))


def test_get_mod_rejects_invalid_mod_id(patch_http):
    patch_http()
    with pytest.raises(gb.GameBananaError):
        asyncio.run(gb.get_mod("abc"))


# ---------------------------------------------------------------------------
# choose_file / resolve_download
# ---------------------------------------------------------------------------

FILE_CLEAN = {
    "file_id": 10,
    "filename": "clean.zip",
    "size_bytes": 1000,
    "download_url": "https://gamebanana.com/dl/10",
    "analysis_clean": True,
    "archived": False,
    "supported": True,
    "analysis_state": "done",
}
FILE_DIRTY = {
    "file_id": 20,
    "filename": "dirty.zip",
    "size_bytes": 1000,
    "download_url": "https://gamebanana.com/dl/20",
    "analysis_clean": False,
    "archived": False,
    "supported": True,
    "analysis_state": "pending",
}
FILE_ARCHIVED = {
    "file_id": 30,
    "filename": "old.zip",
    "size_bytes": 1000,
    "download_url": "https://gamebanana.com/dl/30",
    "analysis_clean": True,
    "archived": True,
    "supported": True,
}


def test_choose_file_prefers_clean_unarchived_supported():
    chosen = gb.choose_file([FILE_ARCHIVED, FILE_DIRTY, FILE_CLEAN])
    assert chosen["file_id"] == 10


def test_choose_file_falls_back_to_newest_unarchived():
    dirty_new = dict(FILE_DIRTY, file_id=21)
    chosen = gb.choose_file([FILE_DIRTY, dirty_new, FILE_ARCHIVED])
    assert chosen["file_id"] == 21


def test_choose_file_respects_explicit_file_id():
    chosen = gb.choose_file([FILE_ARCHIVED, FILE_DIRTY, FILE_CLEAN], 20)
    assert chosen["file_id"] == 20


def test_choose_file_rejects_archived_explicit_file():
    with pytest.raises(gb.GameBananaError) as excinfo:
        gb.choose_file([FILE_ARCHIVED, FILE_CLEAN], 30)
    assert "归档" in str(excinfo.value)


def test_choose_file_rejects_unknown_explicit_file():
    with pytest.raises(gb.GameBananaError):
        gb.choose_file([FILE_CLEAN], 999)


def test_choose_file_no_files_raises():
    with pytest.raises(gb.GameBananaError) as excinfo:
        gb.choose_file([])
    assert "可下载的文件" in str(excinfo.value)


def test_choose_file_all_unsupported_raises():
    unsupported = dict(FILE_CLEAN, filename="texture.png", supported=False)
    with pytest.raises(gb.GameBananaError) as excinfo:
        gb.choose_file([unsupported])
    assert "zip / 7z / rar" in str(excinfo.value)


def test_choose_file_all_archived_raises():
    with pytest.raises(gb.GameBananaError) as excinfo:
        gb.choose_file([FILE_ARCHIVED])
    assert "归档" in str(excinfo.value)


def test_choose_file_oversized_raises():
    oversized = dict(FILE_CLEAN, file_id=40, size_bytes=gb.MAX_FILE_BYTES + 1)
    with pytest.raises(gb.GameBananaError) as excinfo:
        gb.choose_file([oversized])
    assert "上限" in str(excinfo.value)


def test_choose_file_supports_7z_and_rar():
    seven = dict(FILE_CLEAN, file_id=11, filename="mod.7z")
    rar = dict(FILE_CLEAN, file_id=12, filename="mod.rar")
    assert gb.choose_file([seven])["file_id"] == 11
    assert gb.choose_file([rar])["file_id"] == 12


def test_choose_file_accepts_supported_extension_case_insensitive():
    upper = dict(FILE_CLEAN, file_id=13, filename="MOD.ZIP")
    assert gb.choose_file([upper])["file_id"] == 13


def test_resolve_download_returns_file_info(patch_http):
    patch_http(_detail_raw())
    resolved = asyncio.run(gb.resolve_download(753280))
    assert resolved["source"] == "gamebanana"
    assert resolved["mod_id"] == 753280
    assert resolved["name"] == "Shiv Full Rage"
    assert resolved["game_id"] == 20948
    assert resolved["game_name"] == "Deadlock"
    assert resolved["file_id"] == 1930772
    assert resolved["filename"] == "shiv_full_song.zip"
    assert resolved["size_bytes"] == 7390909
    assert resolved["download_url"] == "https://gamebanana.com/dl/1930772"
    assert resolved["analysis_clean"] is True
    assert resolved["page_url"] == "https://gamebanana.com/mods/753280"
    assert resolved["warnings"] == []


def test_resolve_download_explicit_file(patch_http):
    patch_http(
        _detail_raw(
            _aFiles=[
                _file_raw(),
                _file_raw(_idRow=1930000, _sFile="old.7z"),
            ]
        )
    )
    resolved = asyncio.run(gb.resolve_download(753280, file_id=1930000))
    assert resolved["file_id"] == 1930000
    assert resolved["filename"] == "old.7z"


def test_resolve_download_no_files_raises(patch_http):
    patch_http(_detail_raw(_aFiles=[]))
    with pytest.raises(gb.GameBananaError) as excinfo:
        asyncio.run(gb.resolve_download(753280))
    assert "可下载的文件" in str(excinfo.value)


def test_resolve_download_untrusted_url_falls_back_to_canonical(patch_http):
    patch_http(
        _detail_raw(
            _aFiles=[_file_raw(_sDownloadUrl="https://evil.example.com/malware.zip")]
        )
    )
    resolved = asyncio.run(gb.resolve_download(753280))
    assert resolved["download_url"] == "https://gamebanana.com/dl/1930772"


def test_resolve_download_accepts_cdn_subdomain(patch_http):
    patch_http(
        _detail_raw(
            _aFiles=[
                _file_raw(
                    _sDownloadUrl="https://files.gamebanana.com/mods/x/mod.zip",
                )
            ]
        )
    )
    resolved = asyncio.run(gb.resolve_download(753280))
    assert resolved["download_url"] == "https://files.gamebanana.com/mods/x/mod.zip"


# ---------------------------------------------------------------------------
# SSRF / URL 安全辅助
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "http://gamebanana.com/dl/1",
        "https://evil.example.com/dl/1",
        "https://gamebanana.com.evil.example.com/dl/1",
        "https://user:pass@gamebanana.com/dl/1",
        "https://gamebanana.com:8443/dl/1",
        "javascript:alert(1)",
        "",
    ],
)
def test_safe_download_url_rejects_untrusted(url):
    assert gb._safe_download_url(url) == ""


def test_safe_download_and_image_url_keep_gamebanana_domains():
    assert gb._safe_download_url("https://gamebanana.com/dl/1") == (
        "https://gamebanana.com/dl/1"
    )
    assert gb._safe_download_url("https://files.gamebanana.com/x/mod.zip") == (
        "https://files.gamebanana.com/x/mod.zip"
    )
    assert (
        gb._safe_image_url("https://images.gamebanana.com/img/ss/mods/x.jpg")
        == "https://images.gamebanana.com/img/ss/mods/x.jpg"
    )


def test_validate_api_url_only_allows_apiv11_on_gamebanana():
    assert gb._validate_api_url(
        "https://gamebanana.com/apiv11/Mod/1?_csvProperties=_aFiles"
    ) == "https://gamebanana.com/apiv11/Mod/1?_csvProperties=_aFiles"
    for url in (
        "https://gamebanana.com/mods/1",
        "https://images.gamebanana.com/apiv11/x",
        "http://gamebanana.com/apiv11/x",
    ):
        with pytest.raises(gb.GameBananaError):
            gb._validate_api_url(url)


def test_preview_images_ignores_untrusted_base_url():
    icon, images = gb._preview_images(
        {
            "_aPreviewMedia": {
                "_aImages": [
                    {"_sBaseUrl": "https://evil.example.com/img", "_sFile": "x.jpg"},
                    {"_sBaseUrl": "https://images.gamebanana.com/img", "_sFile": "y.jpg"},
                ]
            }
        }
    )
    assert icon == "https://images.gamebanana.com/img/y.jpg"
    assert images == ["https://images.gamebanana.com/img/y.jpg"]


def test_normalize_timestamp_handles_seconds_and_invalid():
    ts, iso = gb._normalize_timestamp(1797052526)
    assert ts == 1797052526
    assert iso.endswith("Z")
    assert gb._normalize_timestamp(0) == (0, "")
    assert gb._normalize_timestamp("bad") == (0, "")


def test_gamebanana_error_message_is_displayable():
    assert str(gb.GameBananaError("")) == "GameBanana 请求失败"
    assert gb.GameBananaError("限流", status=429).status == 429
