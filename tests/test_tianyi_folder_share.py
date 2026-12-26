"""天翼文件夹分享解析回归（现网 listShareDir folderList / rootFileId）。

现网实测（2026-12-26）：
- getShareInfoByCodeV2 对文件夹分享不返回 shareId（仅 fileId/isFolder=true），
  shareId 需由 checkAccessCode 获取；
- listShareDir 把子目录放在 fileListAO.folderList，行内没有 isFolder 字段；
- 文件夹列表的 fileId/shareDirFileId 必须是目录自身的 id（根用 info.fileId），
  误用 shareId 会 400 FileNotFound。

覆盖 tianyi_client.resolve_share 的 folderList 解析/递归遍历/目标目录子树展开，
以及 tianyi_share_resolver 的 root_fileId 与 folderList 修复。全部离线。
"""

from __future__ import annotations

import asyncio

import pytest

import tianyi_client as tc
import tianyi_share_resolver as resolver


class _FakeSession:
    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _install_client_fakes(monkeypatch, *, info, list_handler, check=None):
    """替换 tianyi_client 的会话与分享请求，返回调用记录。"""
    calls = []

    async def fake_request(
        session,
        *,
        cookie,
        profile,
        query_params=None,
        form_params=None,
        referer_url,
        allow_redirects=True,
    ):
        qp = {str(k): str(v) for k, v in (query_params or {}).items()}
        calls.append({"endpoint": profile.endpoint, "query": qp})
        meta = {
            "host": profile.host,
            "method": profile.method,
            "profile": profile.name,
            "endpoint": profile.endpoint,
            "status": 200,
            "body_type": "json",
            "body_preview": "",
        }
        if profile.endpoint.endswith("checkAccessCode.action"):
            return dict(check or {"res_code": 0, "shareId": "SID1"}), meta
        if profile.endpoint.endswith("getShareInfoByCodeV2.action"):
            return dict(info), meta
        if profile.endpoint.endswith("listShareDir.action"):
            payload = list_handler(qp)
            if payload is None:
                raise tc.TianyiApiError("unexpected listShareDir query: %r" % (qp,))
            return payload, meta
        raise AssertionError(f"unexpected endpoint {profile.endpoint}")

    monkeypatch.setattr(tc, "_create_session", lambda **kwargs: _FakeSession())
    monkeypatch.setattr(tc, "_request_share_profile", fake_request)
    monkeypatch.setattr(tc, "_resolve_share_fallback", lambda *a, **k: (_ for _ in ()).throw(AssertionError("no fallback")))
    return calls


def _list_payload(files=None, folders=None):
    return {
        "res_code": 0,
        "fileListAO": {
            "count": len(files or []) + len(folders or []),
            "fileList": list(files or []),
            "folderList": list(folders or []),
        },
    }


def _file_row(file_id, name, size):
    return {"id": file_id, "name": name, "size": size}


def _folder_row(folder_id, name):
    # 现网 folderList 行没有 isFolder 字段。
    return {"id": folder_id, "name": name, "fileLastOpTime": "2026-12-26 12:00:00"}


def test_resolve_share_target_folder_expands_only_that_subtree(monkeypatch):
    info = {
        "res_code": 0,
        "fileId": "ROOT1",
        "isFolder": True,
        "name": "ps3",
    }

    def list_handler(qp):
        fid = qp.get("fileId")
        page = qp.get("pageNum", "1")
        if fid == "ROOT1" and page == "1":
            return _list_payload(
                files=[_file_row("ROOTFILE1", "readme.txt", 10)],
                folders=[_folder_row("CH001", "CH001"), _folder_row("CH002", "CH002")],
            )
        if fid == "CH002" and page == "1":
            return _list_payload(
                files=[
                    _file_row("P1", "PS3CH002.part1.rar", 100),
                    _file_row("P2", "PS3CH002.part2.rar", 200),
                ]
            )
        return None

    calls = _install_client_fakes(monkeypatch, info=info, list_handler=list_handler)

    resolved = asyncio.run(
        tc.resolve_share("https://cloud.189.cn/t/Share123?pwd=abcd", "cookie=1", target_name="CH002")
    )

    list_calls = [c for c in calls if c["endpoint"].endswith("listShareDir.action")]
    # 只列根 + 目标目录 CH002；不应列 CH001，也不应把 shareId 当目录 id。
    assert [c["query"]["fileId"] for c in list_calls] == ["ROOT1", "CH002"]
    assert all(c["query"]["shareId"] == "SID1" for c in list_calls)
    assert list_calls[1]["query"]["shareDirFileId"] == "CH002"

    by_name = {f.name: f for f in resolved.files}
    assert set(by_name) == {"readme.txt", "CH001", "CH002", "PS3CH002.part1.rar", "PS3CH002.part2.rar"}
    assert by_name["CH002"].is_folder is True
    assert by_name["CH002"].path == "CH002"
    assert by_name["CH002"].size == 0
    part = by_name["PS3CH002.part1.rar"]
    assert part.is_folder is False
    assert part.path == "CH002/PS3CH002.part1.rar"
    assert part.folder_path == "CH002"
    assert part.size == 100
    assert resolved.diagnostics["listed_dirs"] == 1
    assert resolved.diagnostics["folder_files"] == 3


def test_resolve_share_walks_all_folders_and_root_pages(monkeypatch):
    info = {"res_code": 0, "shareId": "SID1", "fileId": "ROOT1", "isFolder": True, "name": "root"}

    def list_handler(qp):
        fid = qp.get("fileId")
        page = qp.get("pageNum", "1")
        if fid == "ROOT1" and page == "1":
            return _list_payload(files=[_file_row(f"R{i}", f"r{i}.bin", i + 1) for i in range(60)])
        if fid == "ROOT1" and page == "2":
            return _list_payload(
                files=[_file_row("R60", "r60.bin", 61)],
                folders=[_folder_row("F1", "F1")],
            )
        if fid == "F1" and page == "1":
            return _list_payload(files=[_file_row("IN1", "inner.bin", 7)])
        return None

    calls = _install_client_fakes(monkeypatch, info=info, list_handler=list_handler)

    resolved = asyncio.run(tc.resolve_share("https://cloud.189.cn/t/Share123?pwd=abcd", "cookie=1"))

    list_calls = [c for c in calls if c["endpoint"].endswith("listShareDir.action")]
    root_pages = [c["query"]["pageNum"] for c in list_calls if c["query"]["fileId"] == "ROOT1"]
    assert root_pages == ["1", "2"]
    assert any(c["query"]["fileId"] == "F1" for c in list_calls)

    leaves = [f for f in resolved.files if not f.is_folder]
    assert len(leaves) == 62
    assert sum(1 for f in leaves if f.path.startswith("F1/")) == 1
    inner = next(f for f in leaves if f.name == "inner.bin")
    assert inner.path == "F1/inner.bin"
    assert inner.folder_path == "F1"
    assert resolved.diagnostics["listed_dirs"] == 1
    assert resolved.diagnostics["folders_truncated"] is False


def test_resolve_share_folder_without_children_does_not_fabricate_root_file(monkeypatch):
    info = {"res_code": 0, "shareId": "SID1", "fileId": "ROOT1", "isFolder": True, "name": "empty"}

    def list_handler(qp):
        return _list_payload()

    _install_client_fakes(monkeypatch, info=info, list_handler=list_handler)

    resolved = asyncio.run(tc.resolve_share("https://cloud.189.cn/t/Share123?pwd=abcd", "cookie=1"))
    assert resolved.files == []


def test_resolve_share_single_file_still_falls_back_to_root(monkeypatch):
    info = {"res_code": 0, "shareId": "SID1", "fileId": "ROOT1", "isFolder": False, "name": "only.7z"}

    def list_handler(qp):
        return _list_payload()

    _install_client_fakes(monkeypatch, info=info, list_handler=list_handler)

    resolved = asyncio.run(tc.resolve_share("https://cloud.189.cn/t/Share123?pwd=abcd", "cookie=1"))
    assert [f.name for f in resolved.files] == ["only.7z"]
    assert resolved.files[0].file_id == "ROOT1"
    assert resolved.files[0].path == "only.7z"


def test_build_resolved_share_from_payload_maps_relative_paths():
    resolved = tc._build_resolved_share_from_payload(
        {
            "share_code": "CODE1",
            "share_id": "SID1",
            "pwd": "",
            "files": [
                {
                    "file_id": "F1",
                    "name": "part1.rar",
                    "size": 10,
                    "is_folder": False,
                    "path": "CH097/part1.rar",
                    "folder_path": "CH097",
                },
                {"file_id": "D1", "name": "CH097", "size": 0, "is_folder": True},
            ],
        }
    )
    assert resolved.files[0].path == "CH097/part1.rar"
    assert resolved.files[0].folder_path == "CH097"
    assert resolved.files[1].is_folder is True
    assert resolved.files[1].path == ""


def _install_missing_share_id_fakes(monkeypatch, *, info, check=None):
    calls = []

    async def fake_request(
        session, *, cookie, profile, query_params=None, form_params=None, referer_url, allow_redirects=True
    ):
        qp = {str(k): str(v) for k, v in (query_params or {}).items()}
        calls.append({"endpoint": profile.endpoint, "query": qp})
        meta = {
            "host": profile.host, "method": profile.method, "profile": profile.name,
            "endpoint": profile.endpoint, "status": 200, "body_type": "json", "body_preview": "",
        }
        if profile.endpoint.endswith("checkAccessCode.action"):
            return dict(check or {"res_code": 0, "success": False}), meta
        if profile.endpoint.endswith("getShareInfoByCodeV2.action"):
            return dict(info), meta
        raise AssertionError(f"unexpected endpoint {profile.endpoint}")

    async def fake_html(session, *, share_code, pwd, cookie):
        raise tc.TianyiApiError("分享页解析失败：未找到shareId")

    async def fake_fallback(*args, **kwargs):
        raise tc.TianyiApiError("本地兜底失败")

    monkeypatch.setattr(tc, "_create_session", lambda **kwargs: _FakeSession())
    monkeypatch.setattr(tc, "_request_share_profile", fake_request)
    monkeypatch.setattr(tc, "_fetch_share_id_from_share_page", fake_html)
    monkeypatch.setattr(tc, "_resolve_share_fallback", fake_fallback)
    return calls


def test_resolve_share_missing_pwd_reports_access_code_hint(monkeypatch):
    info = {"res_code": 0, "needAccessCode": 1, "fileId": "ROOT1", "isFolder": True, "name": "ps3"}
    _install_missing_share_id_fakes(monkeypatch, info=info)

    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.resolve_share("https://cloud.189.cn/t/Share123", "cookie=1"))
    assert "需要提取码" in str(excinfo.value)
    assert "?pwd=" in str(excinfo.value)


def test_resolve_share_wrong_pwd_reports_access_code_error(monkeypatch):
    info = {"res_code": 0, "needAccessCode": 1, "fileId": "ROOT1", "isFolder": True, "name": "ps3"}
    _install_missing_share_id_fakes(monkeypatch, info=info, check={"res_code": 0, "success": False})

    with pytest.raises(tc.TianyiApiError) as excinfo:
        asyncio.run(tc.resolve_share("https://cloud.189.cn/t/Share123?pwd=wrong", "cookie=1"))
    assert "提取码错误" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 纯 Python 回退 tianyi_share_resolver
# ---------------------------------------------------------------------------


def _resolver_response(url: str, text: str, *, status: int = 200) -> dict:
    return {
        "status": status,
        "url": url,
        "text": text,
        "body_type": resolver.detect_body_type(text),
        "payload": resolver.parse_json_like(text),
    }


def test_map_files_from_payload_includes_folder_list() -> None:
    payload = {
        "fileListAO": {
            "fileList": [{"id": "F1", "name": "a.7z", "size": "10"}],
            "folderList": [{"id": "D1", "name": "CH001"}, {"name": "missing-id"}],
        }
    }
    files = resolver.map_files_from_payload(payload)
    assert [f["file_id"] for f in files] == ["F1", "D1"]
    assert files[1] == {
        "file_id": "D1",
        "file_name": "CH001",
        "size": 0,
        "is_folder": True,
        "direct_url": "",
    }


def test_resolver_folder_share_uses_root_file_id_and_expands_target(monkeypatch) -> None:
    import json

    info = {"res_code": 0, "res_message": "成功", "fileId": "ROOT1", "isFolder": True, "name": "ps3"}
    check = {"res_code": 0, "res_message": "成功", "shareId": "SID1"}
    root_list = {
        "res_code": 0,
        "fileListAO": {
            "fileList": [{"id": "RF1", "name": "root.bin", "size": "5"}],
            "folderList": [{"id": "CH001", "name": "CH001"}, {"id": "CH097", "name": "CH097"}],
        },
    }
    child_list = {
        "res_code": 0,
        "fileListAO": {
            "fileList": [{"id": "P1", "name": "PS3CH097.part1.rar", "size": "100"}],
            "folderList": [],
        },
    }
    calls = []

    async def handler(url, cookie, extra_headers=None, *, session=None, timeout=None):
        calls.append(url)
        if "checkAccessCode" in url:
            return _resolver_response(url, json.dumps(check))
        if "getShareInfoByCodeV2" in url:
            return _resolver_response(url, json.dumps(info))
        if "listShareDir" in url:
            if "fileId=ROOT1" in url:
                return _resolver_response(url, json.dumps(root_list))
            if "fileId=CH097" in url:
                return _resolver_response(url, json.dumps(child_list))
            raise AssertionError(f"unexpected listShareDir url: {url}")
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(resolver, "request_text", handler)

    result = asyncio.run(
        resolver.resolve_share(
            "https://cloud.189.cn/t/Share123?pwd=abcd",
            "SESSION=1",
            session=object(),
            target_name="CH097",
        )
    )

    list_urls = [u for u in calls if "listShareDir" in u]
    assert len(list_urls) == 2
    assert "shareId=SID1" in list_urls[0] and "fileId=ROOT1" in list_urls[0]
    assert "shareId=SID1" in list_urls[1] and "fileId=CH097" in list_urls[1]
    assert "fileId=SID1" not in list_urls[0]

    by_name = {f["file_name"]: f for f in result["files"]}
    assert by_name["root.bin"]["is_folder"] is False
    assert by_name["CH097"]["is_folder"] is True
    assert by_name["PS3CH097.part1.rar"]["is_folder"] is False
    assert by_name["PS3CH097.part1.rar"]["size"] == 100
    assert by_name["PS3CH097.part1.rar"]["path"] == "CH097/PS3CH097.part1.rar"
    assert by_name["PS3CH097.part1.rar"]["folder_path"] == "CH097"
    assert result["diagnostics"]["folders_listed"] == 1


def test_resolver_folder_without_target_expands_all_children(monkeypatch) -> None:
    import json

    info = {"fileId": "ROOT1", "isFolder": True, "name": "root"}
    check = {"shareId": "SID1"}
    root_list = {
        "fileListAO": {
            "fileList": [],
            "folderList": [{"id": "A", "name": "A"}, {"id": "B", "name": "B"}],
        }
    }
    payloads = {
        "fileId=A": {"fileListAO": {"fileList": [{"id": "FA", "name": "a.bin", "size": "1"}], "folderList": []}},
        "fileId=B": {"fileListAO": {"fileList": [{"id": "FB", "name": "b.bin", "size": "2"}], "folderList": []}},
    }

    async def handler(url, cookie, extra_headers=None, *, session=None, timeout=None):
        if "checkAccessCode" in url:
            return _resolver_response(url, json.dumps(check))
        if "getShareInfoByCodeV2" in url:
            return _resolver_response(url, json.dumps(info))
        if "listShareDir" in url:
            if "fileId=ROOT1" in url:
                return _resolver_response(url, json.dumps(root_list))
            for key, payload in payloads.items():
                if key in url:
                    return _resolver_response(url, json.dumps(payload))
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(resolver, "request_text", handler)

    result = asyncio.run(
        resolver.resolve_share(
            "https://cloud.189.cn/t/Share123?pwd=abcd",
            "SESSION=1",
            session=object(),
        )
    )
    names = {f["file_name"] for f in result["files"]}
    assert {"A", "B", "a.bin", "b.bin"} <= names
    assert result["diagnostics"]["folders_listed"] == 2


def test_resolver_root_pagination_finds_target_folder_on_later_page(monkeypatch) -> None:
    """PS3 根目录 194 个 CHxxx 分 4 页；target CH097 不在第 1 页。"""
    import json

    info = {"fileId": "ROOT1", "isFolder": True, "name": "ps3"}
    check = {"shareId": "SID1"}
    page1_folders = [{"id": f"CH{i:03d}", "name": f"CH{i:03d}"} for i in range(1, 61)]
    page2_folders = [{"id": f"CH{i:03d}", "name": f"CH{i:03d}"} for i in range(61, 121)]
    child_list = {"fileListAO": {"fileList": [{"id": "P1", "name": "PS3CH097.part1.rar", "size": "10"}], "folderList": []}}
    calls = []

    async def handler(url, cookie, extra_headers=None, *, session=None, timeout=None):
        calls.append(url)
        if "checkAccessCode" in url:
            return _resolver_response(url, json.dumps(check))
        if "getShareInfoByCodeV2" in url:
            return _resolver_response(url, json.dumps(info))
        if "listShareDir" in url:
            if "fileId=ROOT1" in url and "pageNum=1" in url:
                return _resolver_response(url, json.dumps({"fileListAO": {"fileList": [], "folderList": page1_folders}}))
            if "fileId=ROOT1" in url and "pageNum=2" in url:
                return _resolver_response(url, json.dumps({"fileListAO": {"fileList": [], "folderList": page2_folders}}))
            if "fileId=ROOT1" in url and "pageNum=3" in url:
                return _resolver_response(url, json.dumps({"fileListAO": {"fileList": [], "folderList": []}}))
            if "fileId=CH097" in url:
                return _resolver_response(url, json.dumps(child_list))
            raise AssertionError(f"unexpected listShareDir url: {url}")
        raise AssertionError(f"unexpected url: {url}")

    monkeypatch.setattr(resolver, "request_text", handler)

    result = asyncio.run(
        resolver.resolve_share(
            "https://cloud.189.cn/t/Share123?pwd=abcd",
            "SESSION=1",
            session=object(),
            target_name="CH097",
        )
    )
    list_urls = [u for u in calls if "listShareDir" in u]
    assert any("fileId=ROOT1" in u and "pageNum=2" in u for u in list_urls)
    assert any("fileId=CH097" in u for u in list_urls)
    leaves = [f for f in result["files"] if not f["is_folder"]]
    assert [f["file_name"] for f in leaves] == ["PS3CH097.part1.rar"]
    assert result["diagnostics"]["folders_listed"] == 1
