"""离线 E2E：用本机 aiohttp TestServer 驱动 tianyi_cloud_upload 的完整 HTTP 请求序列。

被测模块 ``py_modules/tianyi_cloud_upload.py`` 把天翼云盘三个 base URL 硬编码为模块常量；
本测试不联网，而是：

1. 启动真实的 ``aiohttp.web.TestServer``（127.0.0.1 随机端口）；
2. 用 monkeypatch 把 ``WEB_URL`` / ``API_URL`` / ``UPLOAD_URL`` 改写成测试服务器地址
   （模块为此类测试预留的唯一外部注入缝隙），并注入 TestClient 的真实 ClientSession；
3. 跑 ``run_action`` 的 upload / list_versions / download_file，让模块发出真实 HTTP 请求。

测试服务器不只会回假 payload，还会独立校验协议细节，确保覆盖的是「真实请求序列」：

* openapi 请求：Cookie / Sign-Type / User-Agent / Referer / Timestamp / AppKey，并用测试内
  独立实现的 JS localeCompare 兼容签名重算 ``Signature``；
* generateRsaKey：无签名 cookie 链路，返回测试 RSA 公钥（测试内保留 p/q 可解出加密种子）；
* 上传接口：解出 ``EncryptionText`` 里的 encryptSeed，重算 HMAC-SHA1 签名，再用 AES 重新
  加密期望的表单明文，与 URL 里的 params 密文比对（证明表单字段/顺序/编码与协议一致）；
* 分片 PUT：校验请求头（Host/Content-Length 白名单剔除）、分片字节与 part md5；
* commit：独立重算 fileMd5 / sliceMd5 聚合规则并比对；
* 下载：校验 Cookie，按目录中已提交的 userFileId 返回文件字节。

覆盖流程：upload（建目录 -> RSA -> init / 分片 / commit，含目录候选回退与多分片）、
list_versions（目录定位 + .7z 过滤 + 目录不存在时只读）、download_file（openapi 直链 +
落盘，以及 api 签名链路回退）、run_action 错误信封（HTTP 500 / 下载 404）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import re
from pathlib import Path
from urllib.parse import quote

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import cloud_crypto
import tianyi_cloud_upload as cu

COOKIE = "UID=1000; _UET=FAKE-COOKIE"
ACCESS_TOKEN = "FAKE-ACCESS-TOKEN"
SESSION_KEY = "FAKE-SESSION-KEY"
PK_ID = "FAKE-PK-ID-E2E"
UPLOAD_FILE_ID = "upload-e2e-1"
FILE_ID = "uf-e2e-1"
REMOTE_NAME = "云存档 v1.7z"

_JS_URI_SAFE = "-_.!~*'()"  # 与模块 _js_encode_uri_component 的 safe 集合一致


def _encode_uri_component(value: object) -> str:
    """JS encodeURIComponent 等价（上传文件名编码用）。"""
    return quote(str(value), safe=_JS_URI_SAFE)


# ---------------------------------------------------------------------------
# 测试 RSA 密钥对：p、q 取已知梅森素数，n 仅 648 位，纯 Python 解密足够快。
# 服务器把 SPKI DER 的 base64 当作 pubKey 返回；测试内用 (p, q) 解出 encryptSeed。
# ---------------------------------------------------------------------------

_RSA_P = (1 << 127) - 1
_RSA_Q = (1 << 521) - 1
_RSA_E = 65537
_RSA_N = _RSA_P * _RSA_Q
_RSA_D = pow(_RSA_E, -1, (_RSA_P - 1) * (_RSA_Q - 1))
_RSA_MODULUS_BYTES = (_RSA_N.bit_length() + 7) // 8
_RSA_OID = bytes.fromhex("2a864886f70d010101")  # 1.2.840.113549.1.1.1 rsaEncryption


def _der_length(length: int) -> bytes:
    if length < 0x80:
        return bytes([length])
    encoded = length.to_bytes((length.bit_length() + 7) // 8, "big")
    return bytes([0x80 | len(encoded)]) + encoded


def _der_tlv(tag: int, body: bytes) -> bytes:
    return bytes([tag]) + _der_length(len(body)) + body


def _der_integer(value: int) -> bytes:
    raw = value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")
    if raw[0] & 0x80:
        raw = b"\x00" + raw
    return _der_tlv(0x02, raw)


def _build_rsa_spki(n: int, e: int) -> bytes:
    """构造 SubjectPublicKeyInfo DER（天翼 pubKey 的原始形态）。"""
    algorithm = _der_tlv(0x30, _der_tlv(0x06, _RSA_OID) + _der_tlv(0x05, b""))
    rsa_public_key = _der_tlv(0x30, _der_integer(n) + _der_integer(e))
    return _der_tlv(0x30, algorithm + _der_tlv(0x03, b"\x00" + rsa_public_key))


RSA_PUB_KEY_B64 = base64.b64encode(_build_rsa_spki(_RSA_N, _RSA_E)).decode("ascii")


# ---------------------------------------------------------------------------
# 协议校验：独立实现签名 / 解出 encryptSeed / 重算 AES 表单密文
# ---------------------------------------------------------------------------


def _reference_md5_signature(params: dict) -> str:
    """独立实现的 JS localeCompare 兼容签名（签名键均为字母开头，按小写排序等价）。"""
    items = [(str(key), value) for key, value in params.items() if value is not None]
    items.sort(key=lambda item: item[0].lower())
    text = "&".join(f"{key}={value}" for key, value in items)
    return hashlib.md5(text.encode("utf-8")).hexdigest()


def _recover_encrypt_seed(request: web.Request) -> str:
    """用测试私钥解出 EncryptionText 里的 encryptSeed（16~31 位十六进制）。"""
    encryption_text = request.headers.get("EncryptionText") or ""
    assert encryption_text, "上传请求缺少 EncryptionText 头"
    ciphertext = int.from_bytes(base64.b64decode(encryption_text), "big")
    encoded = pow(ciphertext, _RSA_D, _RSA_N).to_bytes(_RSA_MODULUS_BYTES, "big")
    assert encoded[:2] == b"\x00\x02", "EncryptionText 不是 PKCS#1 v1.5 密文"
    separator = encoded.index(b"\x00", 2)
    seed = encoded[separator + 1:]
    assert re.fullmatch(rb"[0-9a-f]{16,31}", seed), f"encryptSeed 非法: {seed!r}"
    return seed.decode("ascii")


def _verify_openapi_signature(request: web.Request, form: dict | None = None) -> None:
    """校验 openapi 站内接口请求（cookie 链路，MD5 签名）。"""
    headers = request.headers
    assert headers.get("Sign-Type") == "1"
    assert headers.get("AppKey") == cu.APP_KEY
    assert headers.get("Cookie") == COOKIE
    assert headers.get("User-Agent") == cu.USER_AGENT
    assert headers.get("Referer") == f"{cu.WEB_URL}/web/main/"
    timestamp = headers.get("Timestamp") or ""
    assert re.fullmatch(r"\d{13}", timestamp), f"Timestamp 非法: {timestamp!r}"
    query = dict(request.query)
    assert query.pop("sessionKey", None) == SESSION_KEY
    signed = dict(query)
    if form:
        signed.update(form)
    signed["Timestamp"] = timestamp
    signed["AppKey"] = headers["AppKey"]
    assert headers.get("Signature") == _reference_md5_signature(signed)


def _verify_api_signed(request: web.Request) -> None:
    """校验 api.cloud.189.cn 签名请求（AccessToken 参与签名，sessionKey 不参与）。"""
    headers = request.headers
    timestamp = headers.get("Timestamp") or ""
    assert re.fullmatch(r"\d{13}", timestamp), f"Timestamp 非法: {timestamp!r}"
    assert headers.get("Accesstoken") == ACCESS_TOKEN
    assert headers.get("Cookie") == COOKIE
    assert "sessionKey" not in request.query
    signed = dict(request.query)
    signed["Timestamp"] = timestamp
    signed["AccessToken"] = ACCESS_TOKEN
    assert headers.get("Signature") == _reference_md5_signature(signed)


def _verify_upload_request(request: web.Request, expected_form_text: str) -> None:
    """校验上传接口请求：encryptSeed 可解、HMAC 签名正确、AES 表单密文与期望明文一致。"""
    seed = _recover_encrypt_seed(request)
    headers = request.headers
    assert headers.get("Cookie") == COOKIE
    assert headers.get("SessionKey") == SESSION_KEY
    assert headers.get("PkId") == PK_ID
    request_id = headers.get("X-Request-ID") or ""
    assert re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", request_id)
    request_date = headers.get("X-Request-Date") or ""
    assert re.fullmatch(r"\d{13}", request_date)
    params_hex = request.query.get("params") or ""
    sign_text = (
        f"SessionKey={SESSION_KEY}&Operate=GET&RequestURI={request.path}"
        f"&Date={request_date}&params={params_hex}"
    )
    expected_signature = hmac.new(seed.encode("ascii"), sign_text.encode("utf-8"), hashlib.sha1).hexdigest()
    assert headers.get("Signature") == expected_signature
    # 用解出的 AES key 重新加密期望明文，与客户端密文逐字节比对（证明表单内容/顺序一致）。
    assert params_hex == cloud_crypto.aes_128_ecb_encrypt_hex(expected_form_text, seed[:16])


# ---------------------------------------------------------------------------
# 假的天翼云盘 HTTP 服务端（真实 aiohttp 应用，记录并校验每个请求）
# ---------------------------------------------------------------------------


def _folder_id_by_names(state: "MockCloudState", names: list[str], root_parent: str = "-11") -> str:
    """按目录名链解析 folder id（同时验证服务端确实见过这些目录）。"""
    parent = root_parent
    for name in names:
        match = next((item for item in state.folders.get(parent, []) if item["name"] == name), None)
        assert match is not None, f"服务端目录不存在: parent={parent} name={name}"
        parent = match["id"]
    return parent


class MockCloudState:
    """测试服务器状态：目录树、文件、上传会话、以及每个协议的完整请求序列。"""

    def __init__(
        self,
        *,
        expected_file: bytes = b"",
        remote_name: str = REMOTE_NAME,
        chunk_size: int = 10 * 1024 * 1024,
        folder_names: tuple[str, ...] = (),
        seed_root: bool = True,
        decoys: dict[str, list[dict]] | None = None,
        file_id: str = FILE_ID,
    ) -> None:
        self.expected_file = bytes(expected_file)
        self.remote_name = remote_name
        self.chunk_size = int(chunk_size)
        self.folder_names = list(folder_names)
        self.file_id = file_id
        self.download_bytes = self.expected_file
        self.folders: dict[str, list[dict]] = {
            "-11": [{"id": "folder-root", "name": cu.CLOUD_SAVE_ROOT_FOLDER}] if seed_root else [],
        }
        self.files: dict[str, list[dict]] = {}
        self.decoys = decoys or {}
        self.next_folder_seq = 0
        self.sequence: list[str] = []
        self.list_queries: list[dict] = []
        self.create_folder_forms: list[dict] = []
        self.batch_create_forms: list[dict] = []
        self.rsa_requests = 0
        self.upload: dict | None = None
        self.commit_calls = 0
        self.openapi_download_queries: list[dict] = []
        self.api_download_queries: list[dict] = []
        self.download_requests: list[dict] = []
        # 每个测试按需覆盖的故障注入开关。
        self.list_status = 200
        self.download_status = 200
        self.openapi_download_mode = "success"  # success / biz_fail / no_url


def _build_mock_cloud_app(state: MockCloudState) -> web.Application:
    """构造天翼云盘协议假服务端；handler 内联校验请求头/签名/密文。"""

    def record(request: web.Request) -> None:
        state.sequence.append(f"{request.method} {request.path}")

    async def handle_list_files(request: web.Request) -> web.StreamResponse:
        record(request)
        _verify_openapi_signature(request)
        query = dict(request.query)
        state.list_queries.append(query)
        if state.list_status != 200:
            return web.Response(status=state.list_status, text="<html>upstream exploded</html>")
        parent = str(query.get("folderId") or "")
        folders = list(state.folders.get(parent, []))
        files = list(state.files.get(parent, []))
        return web.json_response(
            {
                "res_code": "0",
                "fileListAO": {
                    "count": len(folders) + len(files),
                    "folderList": folders,
                    "fileList": [
                        {
                            "id": item["id"],
                            "name": item["name"],
                            "size": item["size"],
                            "lastOpTime": item["lastOpTime"],
                        }
                        for item in files
                    ],
                },
            }
        )

    async def handle_create_folder(request: web.Request) -> web.StreamResponse:
        record(request)
        form = dict(await request.post())
        _verify_openapi_signature(request, form)
        state.create_folder_forms.append(form)
        parent = str(form.get("parentFolderId") or form.get("folderId") or "")
        name = str(form.get("folderName") or form.get("name") or "")
        siblings = state.folders.setdefault(parent, [])
        if not parent or not name or any(item["name"] == name for item in siblings):
            # 真实服务端对同名目录返回业务失败；模块的候选回退应继续尝试下一种接口。
            return web.json_response({"res_code": "1", "res_message": "同名目录已存在"})
        state.next_folder_seq += 1
        folder = {"id": f"folder-{state.next_folder_seq}", "name": name}
        siblings.append(folder)
        state.folders[folder["id"]] = []
        state.files[folder["id"]] = list(state.decoys.get(name, []))
        return web.json_response({"res_code": "0"})

    async def handle_batch_create(request: web.Request) -> web.StreamResponse:
        record(request)
        form = dict(await request.post())
        _verify_openapi_signature(request, form)
        state.batch_create_forms.append(form)
        return web.json_response({"res_code": "1", "res_message": "批量接口不支持"})

    async def handle_rsa_key(request: web.Request) -> web.StreamResponse:
        record(request)
        state.rsa_requests += 1
        assert request.headers.get("Cookie") == COOKIE
        assert request.headers.get("Signature") is None, "cookie 链路不应带签名"
        assert "noCache" in request.query
        return web.json_response({"res_code": "0", "pubKey": RSA_PUB_KEY_B64, "pkId": PK_ID})

    async def handle_init_upload(request: web.Request) -> web.StreamResponse:
        record(request)
        parent = _folder_id_by_names(state, state.folder_names)
        expected_text = (
            f"parentFolderId={parent}"
            f"&fileName={_encode_uri_component(state.remote_name)}"
            f"&fileSize={len(state.expected_file)}"
            f"&sliceSize={state.chunk_size}"
            "&lazyCheck=1"
        )
        _verify_upload_request(request, expected_text)
        state.upload = {
            "uploadFileId": UPLOAD_FILE_ID,
            "parent": parent,
            "fileName": state.remote_name,
            "parts": {},
            "nextPart": 1,
        }
        return web.json_response({"code": "SUCCESS", "data": {"uploadFileId": UPLOAD_FILE_ID}})

    async def handle_upload_urls(request: web.Request) -> web.StreamResponse:
        record(request)
        upload = state.upload
        assert upload is not None, "getMultiUploadUrls 之前没有 init"
        part_number = int(upload["nextPart"])
        offset = (part_number - 1) * state.chunk_size
        chunk = state.expected_file[offset:offset + state.chunk_size]
        part_md5_b64 = base64.b64encode(hashlib.md5(chunk).digest()).decode("ascii")
        expected_text = f"partInfo={part_number}-{part_md5_b64}&uploadFileId={upload['uploadFileId']}"
        _verify_upload_request(request, expected_text)
        upload["nextPart"] = part_number + 1
        request_header = (
            "Content-Type=application/octet-stream"
            f"&X-Upload-Part={part_number}"
            f"&X-Upload-Token=token%2D{part_number}"
            "&Host=evil.invalid"
            "&Content-Length=1"
        )
        return web.json_response(
            {
                "code": "SUCCESS",
                "uploadUrls": {
                    f"partNumber_{part_number}": {
                        "requestURL": f"http://{request.host}/upload/part/{part_number}",
                        "requestHeader": request_header,
                    }
                },
            }
        )

    async def handle_put_part(request: web.Request) -> web.StreamResponse:
        record(request)
        upload = state.upload
        assert upload is not None
        part_number = int(request.match_info["part"])
        body = await request.read()
        offset = (part_number - 1) * state.chunk_size
        assert body == state.expected_file[offset:offset + state.chunk_size], f"分片 {part_number} 内容不一致"
        # requestHeader 里的 Host / Content-Length 必须被模块剔除，实际值由 HTTP 客户端接管。
        assert request.headers.get("X-Upload-Part") == str(part_number)
        assert request.headers.get("X-Upload-Token") == f"token-{part_number}"
        assert request.headers.get("Content-Type") == "application/octet-stream"
        assert request.headers.get("Host") != "evil.invalid"
        assert int(request.headers.get("Content-Length") or -1) == len(body)
        upload["parts"][part_number] = body
        return web.Response(status=200, text="")

    async def handle_commit_upload(request: web.Request) -> web.StreamResponse:
        record(request)
        upload = state.upload
        assert upload is not None, "commit 之前没有 init"
        part_count = int(upload["nextPart"]) - 1
        assert part_count >= 1
        assert set(upload["parts"]) == set(range(1, part_count + 1)), "分片没有全部上传"
        file_md5 = hashlib.md5(state.expected_file).hexdigest()
        if len(state.expected_file) <= state.chunk_size:
            slice_md5 = file_md5
        else:
            part_md5s = [
                hashlib.md5(upload["parts"][index]).hexdigest().upper()
                for index in range(1, part_count + 1)
            ]
            slice_md5 = hashlib.md5("\n".join(part_md5s).encode("utf-8")).hexdigest()
        expected_text = (
            f"uploadFileId={UPLOAD_FILE_ID}&fileMd5={file_md5}&sliceMd5={slice_md5}"
            "&lazyCheck=1&opertype=3"
        )
        _verify_upload_request(request, expected_text)
        state.files.setdefault(upload["parent"], []).append(
            {
                "id": state.file_id,
                "name": upload["fileName"],
                "size": len(state.expected_file),
                "lastOpTime": "2026-12-07 20:00:00",
            }
        )
        state.download_bytes = state.expected_file
        state.commit_calls += 1
        return web.json_response({"code": "SUCCESS", "file": {"userFileId": state.file_id}})

    async def handle_openapi_download_url(request: web.Request) -> web.StreamResponse:
        record(request)
        _verify_openapi_signature(request)
        query = dict(request.query)
        query.pop("sessionKey", None)
        state.openapi_download_queries.append(query)
        if state.openapi_download_mode == "biz_fail":
            return web.json_response({"res_code": "1", "res_message": "无下载权限"})
        if state.openapi_download_mode == "no_url":
            return web.json_response({"res_code": "0", "data": {}})
        return web.json_response(
            {
                "res_code": "0",
                "fileDownloadUrl": f"http://{request.host}/download/{query.get('fileId', '')}",
            }
        )

    async def handle_api_download_url(request: web.Request) -> web.StreamResponse:
        record(request)
        _verify_api_signed(request)
        query = dict(request.query)
        state.api_download_queries.append(query)
        url = f"http://{request.host}/download/{query.get('fileId', '')}?signed=1"
        return web.json_response({"code": "0", "data": {"url": url}})

    async def handle_download(request: web.Request) -> web.StreamResponse:
        record(request)
        state.download_requests.append(
            {"path": request.path, "query": dict(request.query), "cookie": request.headers.get("Cookie")}
        )
        assert request.headers.get("Cookie") == COOKIE
        if state.download_status != 200:
            return web.Response(status=state.download_status, text="download exploded")
        return web.Response(body=state.download_bytes, content_type="application/octet-stream")

    app = web.Application()
    app.router.add_get("/api/open/file/listFiles.action", handle_list_files)
    app.router.add_post("/api/open/file/createFolder.action", handle_create_folder)
    app.router.add_post("/api/open/batch/createBatchTask.action", handle_batch_create)
    app.router.add_get("/api/security/generateRsaKey.action", handle_rsa_key)
    app.router.add_get("/api/open/file/getFileDownloadUrl.action", handle_openapi_download_url)
    app.router.add_get("/open/file/getFileDownloadUrl.action", handle_api_download_url)
    app.router.add_get("/person/initMultiUpload", handle_init_upload)
    app.router.add_get("/person/getMultiUploadUrls", handle_upload_urls)
    app.router.add_get("/person/commitMultiUploadFile", handle_commit_upload)
    app.router.add_put("/upload/part/{part}", handle_put_part)
    app.router.add_get("/download/{file_id}", handle_download)
    return app


async def _run_with_mock_server(monkeypatch, state: MockCloudState, scenario) -> None:
    """启动本地 aiohttp 服务端 -> 改写模块 base URL -> 执行 scenario -> 关闭。"""
    client = TestClient(TestServer(_build_mock_cloud_app(state)))
    await client.start_server()
    base_url = f"http://{client.server.host}:{client.server.port}"
    monkeypatch.setattr(cu, "WEB_URL", base_url)
    monkeypatch.setattr(cu, "API_URL", base_url)
    monkeypatch.setattr(cu, "UPLOAD_URL", base_url)
    try:
        await scenario(client, state, base_url)
    finally:
        await client.close()


# ---------------------------------------------------------------------------
# 请求序列断言用的路径常量（与模块实际调用的 endpoint 一一对应）
# ---------------------------------------------------------------------------

_LIST = "GET /api/open/file/listFiles.action"
_CREATE = "POST /api/open/file/createFolder.action"
_BATCH = "POST /api/open/batch/createBatchTask.action"
_RSA = "GET /api/security/generateRsaKey.action"
_INIT = "GET /person/initMultiUpload"
_PART_URLS = "GET /person/getMultiUploadUrls"
_COMMIT = "GET /person/commitMultiUploadFile"
_DL_OPENAPI = "GET /api/open/file/getFileDownloadUrl.action"
_DL_API = "GET /open/file/getFileDownloadUrl.action"


# ---------------------------------------------------------------------------
# 用例：upload -> list_versions -> download_file 全链路
# ---------------------------------------------------------------------------


def test_run_action_upload_list_download_lifecycle_e2e(monkeypatch, tmp_path):
    """一条真实 HTTP 请求链：建目录、RSA、分片上传/commit、列版本、下载并校验字节。"""
    payload_bytes = bytes(range(256)) * 4  # 1024 字节，单分片
    source = tmp_path / "local-save.7z"
    source.write_bytes(payload_bytes)
    target = tmp_path / "downloaded.7z"
    state = MockCloudState(
        expected_file=payload_bytes,
        remote_name=REMOTE_NAME,
        chunk_size=max(cu.MIN_SLICE_SIZE, cu.DEFAULT_SLICE_SIZE),
        folder_names=(cu.CLOUD_SAVE_ROOT_FOLDER, "games", "g1"),
        decoys={
            "g1": [
                {"id": "decoy-txt", "name": "notes.txt", "size": 7, "lastOpTime": "2026-12-06 10:00:00"},
                {"id": "decoy-7z", "name": "OLD-BACKUP.7Z", "size": 99, "lastOpTime": "2026-12-06 11:00:00"},
            ]
        },
    )

    async def scenario(client: TestClient, cloud: MockCloudState, base_url: str) -> None:
        upload = await cu.run_action(
            {
                "action": "upload",
                "cookie": COOKIE,
                "access_token": ACCESS_TOKEN,
                "session_key": SESSION_KEY,
                "local_file_path": str(source),
                "remote_folder_parts": ["games", "g1"],
                "remote_name": REMOTE_NAME,
            },
            session=client.session,
        )
        assert upload["ok"] is True, upload
        uploaded = upload["data"]
        folder_id = _folder_id_by_names(cloud, list(state.folder_names))
        assert folder_id == "folder-2"
        assert uploaded["folder_id"] == folder_id
        assert uploaded["cloud_path"] == f"/{cu.CLOUD_SAVE_ROOT_FOLDER}/games/g1/{REMOTE_NAME}"
        assert uploaded["remote_name"] == REMOTE_NAME
        assert uploaded["user_file_id"] == FILE_ID
        assert uploaded["file_size"] == len(payload_bytes)
        assert uploaded["chunk_count"] == 1
        assert cloud.upload is not None and cloud.upload["parts"] == {1: payload_bytes}
        assert cloud.commit_calls == 1
        assert cloud.rsa_requests == 1

        # 建目录：根目录直接命中；games / g1 逐级「5 种候选接口」回退后创建成功。
        assert [item["folder_name"] for item in uploaded["ensure_trace"]] == [
            cu.CLOUD_SAVE_ROOT_FOLDER,
            "games",
            "g1",
        ]
        assert [item["created"] for item in uploaded["ensure_trace"]] == [False, True, True]
        assert uploaded["ensure_trace"][0]["found"] is True
        assert [attempt["ok"] for attempt in uploaded["ensure_trace"][1]["attempts"]] == [
            True,
            False,
            False,
            False,
            False,
        ]
        assert len(cloud.create_folder_forms) == 6
        assert len(cloud.batch_create_forms) == 4
        assert cloud.create_folder_forms[0] == {"folderName": "games", "parentFolderId": "folder-root"}

        listing = await cu.run_action(
            {
                "action": "list_versions",
                "cookie": COOKIE,
                "session_key": SESSION_KEY,
                "remote_folder_parts": ["games", "g1"],
            },
            session=client.session,
        )
        assert listing["ok"] is True, listing
        listed = listing["data"]
        assert listed["exists"] is True
        assert listed["folder_id"] == folder_id
        assert listed["trace"] == [
            {"step": "find_folder", "parent_folder_id": "-11", "folder_name": cu.CLOUD_SAVE_ROOT_FOLDER, "found": True},
            {"step": "find_folder", "parent_folder_id": "folder-root", "folder_name": "games", "found": True},
            {"step": "find_folder", "parent_folder_id": "folder-1", "folder_name": "g1", "found": True},
        ]
        # 只返回 .7z（大小写不敏感），且顺序与 listFiles 返回一致。
        assert [item["name"] for item in listed["files"]] == ["OLD-BACKUP.7Z", REMOTE_NAME]
        assert [item["file_id"] for item in listed["files"]] == ["decoy-7z", FILE_ID]
        assert [item["size"] for item in listed["files"]] == [99, len(payload_bytes)]
        assert all(str(item["name"]).lower().endswith(".7z") for item in listed["files"])

        download = await cu.run_action(
            {
                "action": "download_file",
                "cookie": COOKIE,
                "access_token": ACCESS_TOKEN,
                "session_key": SESSION_KEY,
                "file_id": uploaded["user_file_id"],
                "local_file_path": str(target),
            },
            session=client.session,
        )
        assert download["ok"] is True, download
        downloaded = download["data"]
        assert downloaded["file_id"] == FILE_ID
        assert downloaded["download_url"] == f"{base_url}/download/{FILE_ID}"
        assert downloaded["file_size"] == len(payload_bytes)
        assert Path(downloaded["local_file_path"]) == target
        assert target.read_bytes() == payload_bytes
        assert cloud.commit_calls == 1
        assert cloud.openapi_download_queries == [{"fileId": FILE_ID, "dt": "1"}]
        assert cloud.api_download_queries == []
        assert len(cloud.download_requests) == 1
        assert cloud.download_requests[0]["cookie"] == COOKIE
        assert client.session.closed is False  # 注入的 session 由调用方负责关闭

    asyncio.run(_run_with_mock_server(monkeypatch, state, scenario))

    # 逐条钉住真实请求序列：目录 list/create 候选回退 -> RSA -> init/PUT/commit -> 列目录 -> 下载。
    assert state.sequence == (
        [_LIST, _LIST]
        + [_CREATE, _CREATE, _CREATE, _BATCH, _BATCH, _LIST]
        + [_LIST, _CREATE, _CREATE, _CREATE, _BATCH, _BATCH, _LIST]
        + [_RSA, _INIT, _PART_URLS, "PUT /upload/part/1", _COMMIT]
        + [_LIST, _LIST, _LIST, _LIST]
        + [_DL_OPENAPI, f"GET /download/{FILE_ID}"]
    )
    assert state.list_queries[0] == {
        "pageSize": "60",
        "pageNum": "1",
        "mediaType": "0",
        "folderId": "-11",
        "iconOption": "5",
        "orderBy": "lastOpTime",
        "descending": "true",
        "sessionKey": SESSION_KEY,
    }
    assert [query["folderId"] for query in state.list_queries] == [
        "-11",
        "folder-root",
        "folder-root",
        "folder-1",
        "folder-1",
        "-11",
        "folder-root",
        "folder-1",
        "folder-2",
    ]


# ---------------------------------------------------------------------------
# 用例：多分片上传（注入 MIN_SLICE_SIZE，走 upload_file_slices 的真实 HTTP 序列）
# ---------------------------------------------------------------------------


def test_multislice_upload_e2e(monkeypatch, tmp_path):
    """3 个分片的真实 HTTP 序列，并校验 commit 里的 sliceMd5 聚合规则。"""
    payload_bytes = bytes((index * 7 + 3) % 256 for index in range(150))
    source = tmp_path / "multi.7z"
    source.write_bytes(payload_bytes)
    monkeypatch.setattr(cu, "MIN_SLICE_SIZE", 64)  # 生产常量下限 1MB；测试注入小分片
    state = MockCloudState(
        expected_file=payload_bytes,
        remote_name="multi.7z",
        chunk_size=64,
        folder_names=(cu.CLOUD_SAVE_ROOT_FOLDER, "multislice"),
    )

    async def scenario(client: TestClient, cloud: MockCloudState, base_url: str) -> None:
        result = await cu.run_upload(
            {
                "cookie": COOKIE,
                "access_token": ACCESS_TOKEN,
                "session_key": SESSION_KEY,
                "local_file_path": str(source),
                "remote_folder_parts": ["multislice"],
                "remote_name": "multi.7z",
            },
            session=client.session,
            slice_size=64,
        )
        assert result["chunk_count"] == 3
        assert result["file_size"] == 150
        assert result["folder_id"] == "folder-1"
        assert result["cloud_path"] == f"/{cu.CLOUD_SAVE_ROOT_FOLDER}/multislice/multi.7z"
        assert cloud.upload is not None
        assert cloud.upload["parts"] == {
            1: payload_bytes[:64],
            2: payload_bytes[64:128],
            3: payload_bytes[128:],
        }
        assert cloud.commit_calls == 1
        # 只有「父目录不存在」一级需要创建候选回退。
        assert [item["created"] for item in result["ensure_trace"]] == [False, True]
        assert [attempt["ok"] for attempt in result["ensure_trace"][1]["attempts"]] == [
            True,
            False,
            False,
            False,
            False,
        ]

    asyncio.run(_run_with_mock_server(monkeypatch, state, scenario))

    assert state.sequence == (
        [_LIST, _LIST]
        + [_CREATE, _CREATE, _CREATE, _BATCH, _BATCH, _LIST]
        + [_RSA, _INIT]
        + [_PART_URLS, "PUT /upload/part/1"]
        + [_PART_URLS, "PUT /upload/part/2"]
        + [_PART_URLS, "PUT /upload/part/3"]
        + [_COMMIT]
    )


# ---------------------------------------------------------------------------
# 用例：下载直链的 api 签名链路回退
# ---------------------------------------------------------------------------


def test_download_falls_back_to_signed_api_e2e(monkeypatch, tmp_path):
    """openapi 两个候选都业务失败后，走 api 签名链路拿到直链并流式落盘。"""
    payload_bytes = b"cloud-archive-bytes-for-fallback"
    target = tmp_path / "fallback.7z"
    state = MockCloudState(folder_names=(), seed_root=False, file_id="uf-fallback")
    state.download_bytes = payload_bytes
    state.openapi_download_mode = "biz_fail"

    async def scenario(client: TestClient, cloud: MockCloudState, base_url: str) -> None:
        result = await cu.run_action(
            {
                "action": "download_file",
                "cookie": COOKIE,
                "access_token": ACCESS_TOKEN,
                "session_key": SESSION_KEY,
                "file_id": "uf-fallback",
                "local_file_path": str(target),
            },
            session=client.session,
        )
        assert result["ok"] is True, result
        downloaded = result["data"]
        assert downloaded["download_url"] == f"{base_url}/download/uf-fallback?signed=1"
        assert downloaded["file_size"] == len(payload_bytes)
        assert target.read_bytes() == payload_bytes
        assert cloud.openapi_download_queries == [
            {"fileId": "uf-fallback", "dt": "1"},
            {"fileId": "uf-fallback"},
        ]
        assert cloud.api_download_queries == [{"fileId": "uf-fallback", "dt": "1"}]
        assert cloud.download_requests[0]["cookie"] == COOKIE

    asyncio.run(_run_with_mock_server(monkeypatch, state, scenario))

    assert state.sequence == [_DL_OPENAPI, _DL_OPENAPI, _DL_API, "GET /download/uf-fallback"]


# ---------------------------------------------------------------------------
# 用例：列版本只读（不建目录）与错误信封
# ---------------------------------------------------------------------------


def test_list_versions_missing_folder_is_read_only_e2e(monkeypatch):
    """目录不存在时 list_versions 返回 exists=False，且服务端收不到任何 createFolder。

    本用例不注入 session，走模块默认的 ``_create_session`` / ``_session_scope`` 生产路径。
    """
    state = MockCloudState(folder_names=(), seed_root=False)

    async def scenario(client: TestClient, cloud: MockCloudState, base_url: str) -> None:
        result = await cu.run_action(
            {
                "action": "list_versions",
                "cookie": COOKIE,
                "session_key": SESSION_KEY,
                "remote_folder_parts": ["backups"],
            }
        )
        assert result["ok"] is True, result
        listed = result["data"]
        assert listed["exists"] is False
        assert listed["folder_id"] == ""
        assert listed["files"] == []
        assert listed["reason"] == "folder_not_found"
        assert listed["trace"] == [
            {"step": "find_folder", "parent_folder_id": "-11", "folder_name": cu.CLOUD_SAVE_ROOT_FOLDER, "found": False}
        ]
        assert cloud.create_folder_forms == []
        assert cloud.batch_create_forms == []
        assert cloud.rsa_requests == 0
        assert cloud.commit_calls == 0

    asyncio.run(_run_with_mock_server(monkeypatch, state, scenario))
    assert state.sequence == [_LIST]


def test_run_action_error_envelopes_e2e(monkeypatch, tmp_path):
    """HTTP 500 与下载 404 都转成 {"ok": False, "error", "diagnostics"} 信封。"""
    state = MockCloudState(folder_names=(), seed_root=False)
    state.list_status = 500
    state.download_status = 404
    target = tmp_path / "never-written.7z"

    async def scenario(client: TestClient, cloud: MockCloudState, base_url: str) -> None:
        listing = await cu.run_action(
            {
                "action": "list_versions",
                "cookie": COOKIE,
                "session_key": SESSION_KEY,
                "remote_folder_parts": ["backups"],
            },
            session=client.session,
        )
        assert listing["ok"] is False
        assert listing["diagnostics"]["error_type"] == "CloudUploadError"
        assert "status=500" in listing["error"]
        assert "listFiles" in listing["error"]

        download = await cu.run_action(
            {
                "action": "download_file",
                "cookie": COOKIE,
                "access_token": ACCESS_TOKEN,
                "session_key": SESSION_KEY,
                "file_id": "uf-missing",
                "local_file_path": str(target),
            },
            session=client.session,
        )
        assert download["ok"] is False
        assert download["diagnostics"]["error_type"] == "CloudUploadError"
        assert "status=404" in download["error"]
        assert target.exists() is False  # 失败时不应留下半截文件
        assert len(cloud.download_requests) == 1

    asyncio.run(_run_with_mock_server(monkeypatch, state, scenario))
    assert state.sequence == [_LIST, _DL_OPENAPI, "GET /download/uf-missing"]
