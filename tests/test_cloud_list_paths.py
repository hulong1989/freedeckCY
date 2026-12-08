"""离线回归：天翼云盘 listFiles 解析 / 云存档根目录前缀去重 / 冒烟 CLI 目录语义。

背景（真机复现）：
  * 天翼 listFiles.action 的真实响应形如
    {"res_code": 0, "fileListAO": {"count", "fileListSize", "fileList", "folderList"}, "lastRev", ...}；
    list 结果为空通常不是解析失败，而是版本列表契约只保留 .7z，冒烟上传的 .bin 被过滤；
  * scripts/cloud_smoke.py 的 --folder 默认值 freedeckCYCloudSaves 被当作相对目录传入，
    实现层又拼了一次根目录，于是生成 /freedeckCYCloudSaves/freedeckCYCloudSaves 重复层级。

本文件全部离线：HTTP 用鸭子类型 FakeSession/FakeResponse，CLI 的 tianyi_client /
tianyi_cloud_upload 入口全部 monkeypatch，不产生任何网络连接。
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from pathlib import Path

import pytest

import tianyi_cloud_upload as cu

ROOT = Path(__file__).resolve().parent.parent
_SMOKE_SPEC = importlib.util.spec_from_file_location(
    "cloud_smoke_list_paths", ROOT / "scripts" / "cloud_smoke.py"
)
assert _SMOKE_SPEC and _SMOKE_SPEC.loader
cloud_smoke = importlib.util.module_from_spec(_SMOKE_SPEC)
sys.modules["cloud_smoke_list_paths"] = cloud_smoke
_SMOKE_SPEC.loader.exec_module(cloud_smoke)


# ---------------------------------------------------------------------------
# 测试替身：aiohttp ClientSession / response（仅 list 用到的 text/status）
# ---------------------------------------------------------------------------


class FakeResponse:
    def __init__(self, status=200, *, json_body=None, text=""):
        self.status = status
        self._text = text if json_body is None else json.dumps(json_body, ensure_ascii=False)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self):
        return self._text


class FakeSession:
    """记录请求并按 handler 返回 FakeResponse；不产生任何网络连接。"""

    def __init__(self, handler):
        self.handler = handler
        self.calls = []

    def request(self, method, url, **kwargs):
        call = {"method": str(method).upper(), "url": str(url), "headers": dict(kwargs.get("headers") or {})}
        self.calls.append(call)
        return self.handler(call)


def run(coro):
    return asyncio.run(coro)


def json_response(payload, status=200):
    return FakeResponse(status, json_body=payload)


# 与 2026-12-08 真机 listFiles 响应同构（字段名/类型/嵌套层级一致，值已脱敏）。
REAL_FOLDER_LISTFILES_PAYLOAD = {
    "res_code": 0,
    "res_message": "成功",
    "lastRev": "20261208155726",
    "fileListAO": {
        "count": 3,
        "fileListSize": 0,
        "fileList": [],
        "folderList": [
            {
                "createDate": "2026-12-08 15:57:26",
                "fileCata": 1,
                "fileCount": 1,
                "fileListSize": 1,
                "id": "224981290828383410",
                "lastOpTime": "2026-12-08 15:57:26",
                "name": "freedeckCYSmoke_20261208",
                "parentId": "-11",
                "rev": "20261208155726",
                "starLabel": 2,
            },
            {"id": "925011290831531730", "name": "freedeckCYCloudSaves", "lastOpTime": "2026-12-08 15:56:56"},
            {"id": "724011288280188795", "name": "79356", "lastOpTime": "2026-11-17 21:34:33"},
        ],
    },
}

REAL_FILE_LISTFILES_PAYLOAD = {
    "res_code": 0,
    "res_message": "成功",
    "lastRev": "20261208155733",
    "fileListAO": {
        "count": 1,
        "fileListSize": 1,
        "folderList": [],
        "fileList": [
            {
                "createDate": "2026-12-08 15:57:33",
                "fileCata": 0,
                "id": "623101290846110098",
                "lastOpTime": "2026-12-08 15:57:33",
                "md5": "00000000000000000000000000000000",
                "mediaType": 0,
                "name": "freedeckcy-smoke.bin",
                "rev": "20261208155733",
                "size": 4096,
                "starLabel": 0,
            }
        ],
    },
}


# ---------------------------------------------------------------------------
# 1. listFiles 真实响应形状解析（fileListAO / fileList / folderList / res_code）
# ---------------------------------------------------------------------------


def test_list_files_parses_real_tianyi_payload():
    session = FakeSession(lambda call: json_response(REAL_FILE_LISTFILES_PAYLOAD))
    files = run(cu.list_files(session, cookie="c", session_key="s", parent_folder_id="F1"))
    assert files == [
        {
            "file_id": "623101290846110098",
            "name": "freedeckcy-smoke.bin",
            "size": 4096,
            "last_op_time": "2026-12-08 15:57:33",
        }
    ]
    assert len(session.calls) == 1
    url = session.calls[0]["url"]
    assert "folderId=F1" in url and "pageNum=1" in url and "mediaType=0" in url


def test_list_folders_parses_real_tianyi_payload():
    session = FakeSession(lambda call: json_response(REAL_FOLDER_LISTFILES_PAYLOAD))
    folders = run(cu.list_folders(session, cookie="c", session_key="s", parent_folder_id="-11"))
    assert folders == [
        {"id": "224981290828383410", "name": "freedeckCYSmoke_20261208"},
        {"id": "925011290831531730", "name": "freedeckCYCloudSaves"},
        {"id": "724011288280188795", "name": "79356"},
    ]


@pytest.mark.parametrize(
    "file_list_ao",
    [
        {},  # 完全没有 fileList
        {"fileList": None},  # fileList 为 null
        {"fileList": []},  # 空列表
        {"fileList": [], "count": 0},
    ],
)
def test_list_files_tolerates_missing_or_null_file_list(file_list_ao):
    session = FakeSession(lambda call: json_response({"res_code": 0, "fileListAO": file_list_ao}))
    assert run(cu.list_files(session, cookie="c", session_key="s", parent_folder_id="F")) == []
    assert len(session.calls) == 1  # 空列表/缺失时只请求一页


def test_list_files_skips_rows_without_id_or_name_and_keeps_file_id_stable():
    payload = {
        "res_code": 0,
        "fileListAO": {
            "count": 2,
            "fileList": [
                {"id": "keep-1", "name": "keep.bin", "size": 1},
                {"id": "bad-id", "size": 2},
            ],
        },
    }
    rows = run(
        cu.list_files(FakeSession(lambda call: json_response(payload)), cookie="c", session_key="s",
                      parent_folder_id="F")
    )
    assert [row["file_id"] for row in rows] == ["keep-1"]
    # 同一 payload 解析两次得到相同 file_id（调用方按 file_id 下载/去重）。
    again = run(
        cu.list_files(FakeSession(lambda call: json_response(payload)), cookie="c", session_key="s",
                      parent_folder_id="F")
    )
    assert [row["file_id"] for row in again] == ["keep-1"]


# ---------------------------------------------------------------------------
# 2. 根目录前缀去重：normalize_remote_folder_parts / cloud_folder_path
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("freedeckCYCloudSaves", []),
        ("/freedeckCYCloudSaves/", []),
        ("FREEDECKCYCLOUDSAVES", []),  # 大小写不敏感
        ("freedeckCYCloudSaves/games", ["games"]),
        ("/freedeckCYCloudSaves/games/g1/", ["games", "g1"]),
        (["freedeckCYCloudSaves", "games"], ["games"]),
        (["games", "g1"], ["games", "g1"]),  # 插件集成传相对 game_key：不变
        (None, []),
        # 只去一层：显式定位历史误建的嵌套同名目录仍然可用
        (["freedeckCYCloudSaves", "freedeckCYCloudSaves"], ["freedeckCYCloudSaves"]),
        (["freedeckCYCloudSaves", "freedeckCYCloudSaves", "x"], ["freedeckCYCloudSaves", "x"]),
        (["a/b", r"c\d"], ["a_b", "c_d"]),  # 沿用 normalize_folder_name 的路径分隔符处理
    ],
)
def test_normalize_remote_folder_parts_strips_one_root_prefix(raw, expected):
    assert cu.normalize_remote_folder_parts(raw) == expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("freedeckCYCloudSaves", "/freedeckCYCloudSaves"),
        ("freedeckCYCloudSaves/games/g1", "/freedeckCYCloudSaves/games/g1"),
        (None, "/freedeckCYCloudSaves"),
    ],
)
def test_cloud_folder_path_never_duplicates_root(raw, expected):
    assert cu.cloud_folder_path(raw) == expected


# ---------------------------------------------------------------------------
# 3. list_versions 契约（.7z）vs list_cloud_files 诊断（全部文件）
# ---------------------------------------------------------------------------


def _fake_list_chain(monkeypatch, files):
    recorded = {}

    async def fake_find(session, *, cookie, session_key, parts):
        recorded["find_parts"] = list(parts)
        return {"ok": True, "folder_id": "F1", "trace": [{"step": "find_folder", "found": True}]}

    async def fake_list(session, *, cookie, session_key, parent_folder_id):
        recorded["parent_folder_id"] = parent_folder_id
        return list(files)

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    monkeypatch.setattr(cu, "list_files", fake_list)
    return recorded


def test_list_versions_filters_7z_but_list_cloud_files_returns_all(monkeypatch):
    files = [
        {"file_id": "f1", "name": "backup.7z", "size": 10, "last_op_time": ""},
        {"file_id": "f2", "name": "smoke.bin", "size": 20, "last_op_time": ""},
        {"file_id": "f3", "name": "UPPER.7Z", "size": 30, "last_op_time": ""},
    ]
    recorded = _fake_list_chain(monkeypatch, files)
    fake_session = object()

    versions = run(
        cu._list_versions_impl(
            fake_session, cookie="c", session_key="s", remote_folder_parts=["games"]
        )
    )
    assert [row["file_id"] for row in versions["files"]] == ["f1", "f3"]
    assert versions["exists"] is True and versions["folder_id"] == "F1"
    assert recorded["find_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]
    assert recorded["parent_folder_id"] == "F1"

    recorded.clear()
    full = run(
        cu.list_cloud_files("c", "ignored-token", ["games"], "s", session=fake_session)
    )
    assert [row["file_id"] for row in full["files"]] == ["f1", "f2", "f3"]
    assert full["exists"] is True and full["folder_id"] == "F1"
    assert recorded["find_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]


def test_list_cloud_files_missing_folder_shape_and_root_dedup(monkeypatch):
    recorded = {}

    async def fake_find(session, *, cookie, session_key, parts):
        recorded["find_parts"] = list(parts)
        return {
            "ok": False, "folder_id": "", "trace": [{"step": "find_folder", "found": False}],
            "reason": "folder_not_found", "missing_name": "games",
        }

    async def fake_list(session, *, cookie, session_key, parent_folder_id):
        raise AssertionError("目录不存在时不应再列文件")

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    monkeypatch.setattr(cu, "list_files", fake_list)
    result = run(
        cu.list_cloud_files("c", "a", "/freedeckCYCloudSaves/games", "s", session=object())
    )
    assert result["exists"] is False and result["files"] == []
    assert result["reason"] == "folder_not_found"
    assert recorded["find_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]


def test_list_cloud_files_requires_cookie():
    with pytest.raises(cu.CloudUploadError) as excinfo:
        run(cu.list_cloud_files("  ", "a", ["games"]))
    assert "缺少 cookie" in str(excinfo.value)


# ---------------------------------------------------------------------------
# 4. run_upload / run_list_versions / 集成入口：调用方传完整路径也不重复根目录
# ---------------------------------------------------------------------------


def _stub_upload_pipeline(monkeypatch, *, folder_id="F1"):
    recorded = {}

    async def fake_ensure(session, *, cookie, session_key, parts):
        recorded["ensure_parts"] = list(parts)
        return {"folder_id": folder_id, "trace": []}

    async def fake_rsa(session, *, cookie, access_token):
        return {"pub_key": "P", "pk_id": "K"}

    async def fake_upload(session, **kwargs):
        recorded["upload_kwargs"] = kwargs
        return {"user_file_id": "U1", "file_size": 1, "chunk_count": 1}

    monkeypatch.setattr(cu, "ensure_folder_path", fake_ensure)
    monkeypatch.setattr(cu, "get_rsa_key", fake_rsa)
    monkeypatch.setattr(cu, "upload_file_slices", fake_upload)
    return recorded


@pytest.mark.parametrize(
    "remote_folder_parts",
    [
        ["freedeckCYCloudSaves", "games"],
        "/freedeckCYCloudSaves/games",
    ],
)
def test_run_upload_dedupes_root_prefix(monkeypatch, tmp_path, remote_folder_parts):
    local_file = tmp_path / "save.7z"
    local_file.write_bytes(b"x")
    recorded = _stub_upload_pipeline(monkeypatch)
    result = run(
        cu.run_upload(
            {
                "cookie": "c",
                "access_token": "a",
                "session_key": "s",
                "local_file_path": str(local_file),
                "remote_folder_parts": remote_folder_parts,
            },
            session=object(),
        )
    )
    assert recorded["ensure_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]
    assert result["cloud_path"] == "/freedeckCYCloudSaves/games/save.7z"
    assert result["folder_id"] == "F1"


def test_run_upload_root_folder_only_has_no_second_level(monkeypatch, tmp_path):
    local_file = tmp_path / "save.7z"
    local_file.write_bytes(b"x")
    recorded = _stub_upload_pipeline(monkeypatch)
    result = run(
        cu.run_upload(
            {
                "cookie": "c",
                "access_token": "a",
                "session_key": "s",
                "local_file_path": str(local_file),
                "remote_folder_parts": ["freedeckCYCloudSaves"],
            },
            session=object(),
        )
    )
    assert recorded["ensure_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER]
    assert result["cloud_path"] == "/freedeckCYCloudSaves/save.7z"


@pytest.mark.parametrize(
    "remote_folder_parts",
    [["freedeckCYCloudSaves", "games"], "/freedeckCYCloudSaves/games"],
)
def test_run_list_versions_dedupes_root_prefix(monkeypatch, remote_folder_parts):
    recorded = {}

    async def fake_find(session, *, cookie, session_key, parts):
        recorded["find_parts"] = list(parts)
        return {"ok": True, "folder_id": "F1", "trace": []}

    async def fake_list(session, *, cookie, session_key, parent_folder_id):
        return [{"file_id": "f1", "name": "save.7z", "size": 1, "last_op_time": ""}]

    monkeypatch.setattr(cu, "find_folder_path", fake_find)
    monkeypatch.setattr(cu, "list_files", fake_list)
    result = run(
        cu.run_list_versions(
            {"cookie": "c", "session_key": "s", "remote_folder_parts": remote_folder_parts},
            session=object(),
        )
    )
    assert recorded["find_parts"] == [cu.CLOUD_SAVE_ROOT_FOLDER, "games"]
    assert [row["file_id"] for row in result["files"]] == ["f1"]


def test_integration_entrypoints_dedupe_root_prefix(monkeypatch):
    upload_payloads = []
    list_calls = []

    async def fake_run_upload(payload, *, session=None, timeout_seconds=360.0,
                              slice_size=cu.DEFAULT_SLICE_SIZE):
        upload_payloads.append(dict(payload))
        return {}

    async def fake_list_impl(session, *, cookie, session_key, remote_folder_parts):
        list_calls.append(list(remote_folder_parts))
        return {"exists": True, "folder_id": "F1", "files": [], "trace": []}

    monkeypatch.setattr(cu, "run_upload", fake_run_upload)
    monkeypatch.setattr(cu, "_list_versions_impl", fake_list_impl)
    run(cu.upload_archive("c", "a", "s", "/tmp/a.7z", "freedeckCYCloudSaves/games", "a.7z", session=object()))
    listed = run(
        cu.list_archives("c", "a", "/freedeckCYCloudSaves/games", "s", session=object())
    )
    assert upload_payloads[0]["remote_folder_parts"] == ["games"]
    assert list_calls == [["games"]]
    assert listed == []


# ---------------------------------------------------------------------------
# 5. cloud_smoke CLI：--folder 相对根目录语义 + list 展示非 .7z 文件
# ---------------------------------------------------------------------------


def _smoke_args(**overrides):
    base = {
        "action": "list", "cookie": "c", "cookie_file": "", "file": "", "file_id": "",
        "output": "", "folder": "", "impl": "", "json": True,
    }
    base.update(overrides)
    return argparse.Namespace(**base)


def test_smoke_folder_helpers_dedupe_root():
    assert cloud_smoke._remote_folder_parts("freedeckCYCloudSaves") == []
    assert cloud_smoke._remote_folder_parts("/freedeckCYCloudSaves/games/g1/") == ["games", "g1"]
    assert cloud_smoke._remote_folder_parts(["freedeckCYCloudSaves", "games"]) == ["games"]
    assert cloud_smoke._remote_folder_parts(["games"]) == ["games"]
    assert cloud_smoke._folder_display_path(["games", "g1"]) == "/freedeckCYCloudSaves/games/g1"
    assert cloud_smoke._folder_display_path([]) == "/freedeckCYCloudSaves"


def test_smoke_redact_hides_download_url_credentials():
    url = (
        "https://download.cloud.189.cn/file/downloadFile.action"
        "?dt=51&expired=1796717423547&sk=SECRET-SK&ufi=123&zyc=5"
        "&token=SECRET-TOKEN&accessToken=SECRET-AT"
    )
    text = json.dumps(cloud_smoke._redact({"download_url": url}))
    assert "SECRET" not in text
    assert "sk=<redacted>" in text and "token=<redacted>" in text
    assert "https://download.cloud.189.cn/file/downloadFile.action?dt=51" in text


def test_smoke_list_shows_uploaded_non_7z_file_with_stable_file_id(monkeypatch, capsys):
    seen = {}

    async def fake_archives(**kwargs):
        seen["archives_parts"] = list(kwargs["remote_folder_parts"])
        return {"exists": True, "folder_id": "224981290828383410", "files": []}

    async def fake_token(cookie):
        return "AT"

    async def fake_session_key(cookie, access_token):
        return "SK"

    async def fake_all_files(cookie, access_token, remote_folder, session_key="", **kwargs):
        seen["all"] = {"folder": list(remote_folder), "session_key": session_key}
        return {
            "exists": True,
            "folder_id": "224981290828383410",
            "files": [
                {"file_id": "623101290846110098", "name": "freedeckcy-smoke.bin",
                 "size": 4096, "last_op_time": "2026-12-08 15:57:33"}
            ],
            "trace": [],
        }

    monkeypatch.setattr(cloud_smoke.tianyi_client, "list_cloud_archives", fake_archives)
    monkeypatch.setattr(cloud_smoke.tianyi_client, "fetch_access_token", fake_token)
    monkeypatch.setattr(cloud_smoke.tianyi_client, "fetch_session_key", fake_session_key)
    monkeypatch.setattr(cloud_smoke.tianyi_cloud_upload, "list_cloud_files", fake_all_files)

    code = asyncio.run(
        cloud_smoke._run(_smoke_args(folder="/freedeckCYCloudSaves/freedeckCYSmoke_20261208"))
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert seen["archives_parts"] == ["freedeckCYSmoke_20261208"]
    assert seen["all"]["folder"] == ["freedeckCYSmoke_20261208"]
    assert seen["all"]["session_key"] == "SK"
    assert payload["cloud_path"] == "/freedeckCYCloudSaves/freedeckCYSmoke_20261208"
    assert payload["folder"] == ["freedeckCYSmoke_20261208"]
    assert payload["exists"] is True
    assert payload["folder_id"] == "224981290828383410"
    assert payload["archives"] == []
    assert payload["files"] == [
        {"file_id": "623101290846110098", "name": "freedeckcy-smoke.bin",
         "size": 4096, "last_op_time": "2026-12-08 15:57:33"}
    ]


def test_smoke_list_7z_contract_result_skips_extra_round_trip(monkeypatch, capsys):
    async def fake_archives(**kwargs):
        return {
            "exists": True,
            "folder_id": "F1",
            "files": [{"file_id": "uf-7z", "name": "save.7z", "size": 1, "last_op_time": ""}],
        }

    async def forbidden_all_files(*args, **kwargs):
        raise AssertionError("版本列表非空时不应再请求全部文件列表")

    monkeypatch.setattr(cloud_smoke.tianyi_client, "list_cloud_archives", fake_archives)
    monkeypatch.setattr(cloud_smoke.tianyi_cloud_upload, "list_cloud_files", forbidden_all_files)
    code = asyncio.run(cloud_smoke._run(_smoke_args(folder="freedeckCYCloudSaves/backups")))
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["cloud_path"] == "/freedeckCYCloudSaves/backups"
    assert payload["archives"] == payload["files"] == [
        {"file_id": "uf-7z", "name": "save.7z", "size": 1, "last_op_time": ""}
    ]


def test_smoke_list_missing_folder_reports_reason_without_extra_listing(monkeypatch, capsys):
    async def fake_archives(**kwargs):
        return {"exists": False, "folder_id": "", "files": [],
                "reason": "folder_not_found", "trace": []}

    async def forbidden_all_files(*args, **kwargs):
        raise AssertionError("目录不存在时不应再请求全部文件列表")

    monkeypatch.setattr(cloud_smoke.tianyi_client, "list_cloud_archives", fake_archives)
    monkeypatch.setattr(cloud_smoke.tianyi_cloud_upload, "list_cloud_files", forbidden_all_files)
    code = asyncio.run(cloud_smoke._run(_smoke_args(folder="freedeckCYCloudSaves/missing")))
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["exists"] is False
    assert payload["reason"] == "folder_not_found"
    assert payload["cloud_path"] == "/freedeckCYCloudSaves/missing"
    assert payload["folder"] == ["missing"]


def test_smoke_upload_dedupes_root_prefix(monkeypatch, capsys):
    seen = {}

    async def fake_upload(**kwargs):
        seen.update(kwargs)
        return {"cloud_path": "/freedeckCYCloudSaves/freedeckcy-smoke.7z", "folder_id": "F1"}

    monkeypatch.setattr(cloud_smoke.tianyi_client, "upload_archive_to_cloud", fake_upload)
    code = asyncio.run(
        cloud_smoke._run(
            _smoke_args(action="upload", file="F:/tmp/freedeckcy-smoke.7z", folder="freedeckCYCloudSaves")
        )
    )
    assert code == 0
    payload = json.loads(capsys.readouterr().out)
    assert seen["remote_folder_parts"] == []
    assert seen["local_file_path"] == "F:/tmp/freedeckcy-smoke.7z"
    assert payload["folder"] == []
    assert payload["cloud_path"] == "/freedeckCYCloudSaves"
    assert payload["data"]["cloud_path"] == "/freedeckCYCloudSaves/freedeckcy-smoke.7z"
