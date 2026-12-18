# tianyi_cloud_upload.py - 天翼云盘上传 / 列版本 / 下载的纯 Python 实现。
# P1.4「去掉 Node 依赖」：本模块是 py_modules/node_fallback/tianyi_cloud_upload.js（ESM，3 个 action）与
# py_modules/node_fallback/tianyi_cloud_upload.cjs（CommonJS，仅 upload）的纯 Python 等价实现；Node 版本保留为回退。
# 只依赖标准库 + aiohttp；AES-128-ECB / RSA PKCS#1 v1.5 / MD5 / HMAC-SHA1 统一来自
# py_modules/cloud_crypto.py（其 md5_signature 排序与 JS localeCompare 一致，保证与 Node 字节级一致）。
# JS 函数对应关系（便于与 Node 版对照维护）：
#   request_open_api <- requestOpenApi        request_api_signed <- requestApiSigned
#   request_json_get <- requestJsonGet        list_folders/list_files <- listFolders/listFiles
#   create_folder_candidates <- createFolderCandidates   ensure_folder_path <- ensureFolderPath
#   find_folder_path <- findFolderPath        get_rsa_key <- getRsaKey
#   upload_request <- uploadRequest           parse_request_header_pairs <- parseRequestHeaderPairs
#   upload_file_slices <- uploadFileSlices    get_cloud_file_download_url <- getCloudFileDownloadUrl
#   extract_download_url <- extractDownloadUrl  download_url_to_file <- downloadUrlToFile
#   run_upload/run_list_versions/run_download_file <- runUpload/runListVersions/runDownloadFile
#   run_action <- JS stdin/stdout JSON 信封契约（{"ok": bool, "data": ...}）
# 对外集成入口（异步，供 py_modules/tianyi_client.py 切换）：
#   upload_archive(cookie, access_token, session_key, local_path, remote_folder, remote_name, *, timeout=360.0) -> dict
#   list_archives(cookie, access_token, remote_folder, session_key="", *, timeout=180.0) -> list
#   list_cloud_files(cookie, access_token, remote_folder, session_key="", *, timeout=180.0) -> dict（诊断用，全部文件）
#   download_archive(cookie, access_token, file_id, local_path, session_key="", *, timeout=600.0) -> dict
# remote_folder(_parts) 始终按「相对 CLOUD_SAVE_ROOT_FOLDER」解释；若调用方传入的路径已含
# 根目录名（如 CLI 默认 --folder freedeckCYCloudSaves），normalize_remote_folder_parts 会去掉
# 开头一层，避免 /freedeckCYCloudSaves/freedeckCYCloudSaves 重复层级。
# 离线可测：底层函数首参为鸭子类型 session（aiohttp.ClientSession 兼容），编排函数支持 session=<预构造会话> 注入，测试无需真实网络。

from __future__ import annotations

import base64
import hashlib
import json
import math
import os
import random
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Mapping, Optional, Sequence, Tuple, Union
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit, urlunsplit

import aiohttp

from cloud_crypto import (
    aes_128_ecb_encrypt_hex, hmac_sha1_hex, md5_hex,
    md5_signature, rsa_encrypt_base64, uuid_no_dash,
)

WEB_URL = "https://cloud.189.cn"
API_URL = "https://api.cloud.189.cn"
UPLOAD_URL = "https://upload.cloud.189.cn"
APP_KEY = "600100422"
ROOT_FOLDER_ID = "-11"
DEFAULT_SLICE_SIZE = 10 * 1024 * 1024
# JS 版硬编码的下限（Math.max(1000*1000, sliceSize)）；独立常量便于测试注入小分片。
MIN_SLICE_SIZE = 1024 * 1024
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.6478.183 Safari/537.36"
)
CLOUD_SAVE_ROOT_FOLDER = "freedeckCYCloudSaves"
MAX_FOLDER_PAGES = 20  # 与 JS 一致：目录最多翻 20 页
MAX_FILE_PAGES = 30  # 与 JS 一致：文件最多翻 30 页
PAGE_SIZE = 60
_SUCCESS_CODES = frozenset({"0", "SUCCESS", "success"})  # 与 JS ensureSuccessPayload 一致
# PUT 分片头里由 HTTP 客户端接管的头：Node fetch 会忽略，aiohttp 会与自动值冲突，故显式剔除。
_PUT_HEADER_BLOCKLIST = frozenset({"host", "content-length", "transfer-encoding", "connection"})
UPLOAD_TIMEOUT_SECONDS = 360.0
LIST_TIMEOUT_SECONDS = 180.0
DOWNLOAD_TIMEOUT_SECONDS = 600.0
_DOWNLOAD_CHUNK_SIZE = 64 * 1024


class CloudUploadError(RuntimeError):
    """云盘上传/列版本/下载异常；语义对齐 tianyi_client.TianyiApiError（RuntimeError + diagnostics）。"""

    def __init__(self, message: str, *, diagnostics: Optional[Dict[str, object]] = None):
        super().__init__(str(message))
        self.diagnostics: Dict[str, object] = diagnostics or {}


# --- 小工具（对应 JS nowMs / shortText / appendQuery / parseJsonSafe / firstString） ---


def now_ms() -> int:
    """毫秒时间戳（对应 JS Date.now()）。"""
    return int(time.time() * 1000)


def short_text(value: object, limit: int = 320) -> str:
    """压成单行文本并超长截断（对应 JS shortText）。"""
    text = str(value or "").replace("\r", "\\r").replace("\n", "\\n")
    return text if len(text) <= limit else text[:limit] + "..."


def append_query(url: str, query: Optional[Mapping[str, object]] = None) -> str:
    """向 URL 追加查询参数；None/空串跳过、同名覆盖（对应 JS appendQuery）。"""
    parts = urlsplit(str(url))
    pairs: List[Tuple[str, str]] = parse_qsl(parts.query, keep_blank_values=True)
    for raw_key, raw_value in dict(query or {}).items():
        if raw_value is None or raw_value == "":
            continue
        key, value = str(raw_key), str(raw_value)
        for index, (existing_key, _existing_value) in enumerate(pairs):
            if existing_key == key:
                pairs[index] = (key, value)
                break
        else:
            pairs.append((key, value))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), parts.fragment))


def parse_json_safe(text: object) -> object:
    """解析 JSON，失败返回 None（对应 JS parseJsonSafe）。"""
    try:
        return json.loads(str(text or ""))
    except Exception:
        return None


def first_string(*values: object) -> str:
    """返回第一个 trim 后非空的字符串值（对应 JS firstString）。"""
    for value in values:
        if not value:
            continue
        text = str(value).strip()
        if text:
            return text
    return ""


def _json_compact(value: object) -> str:
    """紧凑 JSON（对齐 JSON.stringify），用于错误诊断。"""
    try:
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    except Exception:
        return str(value)


def _first_dict(value: object) -> Dict[str, Any]:
    """安全取字典，非字典返回空字典。"""
    return value if isinstance(value, dict) else {}


def _js_encode_uri_component(value: object) -> str:
    """等价 JS encodeURIComponent（上传文件名用）。"""
    return quote(str(value), safe="-_.!~*'()")


def _js_number(value: object) -> float:
    """近似 JS Number()：None -> NaN，空串 -> 0，非法 -> NaN。"""
    if value is None:
        return float("nan")
    if isinstance(value, bool):
        return 1.0 if value else 0.0
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError:
        return float("nan")


def _js_floor_size(value: object) -> int:
    """对齐 JS: Number.isFinite(size) ? Math.max(0, Math.floor(size)) : 0。"""
    number = _js_number(value)
    return max(0, int(math.floor(number))) if math.isfinite(number) else 0


def _js_or(*values: object) -> object:
    """近似 JS `a || b || c || 0`：返回第一个真值，否则 0。"""
    for value in values:
        if value:
            return value
    return 0


def normalize_folder_name(value: object) -> str:
    """规整目录名：trim 且把路径分隔符替换为下划线（对应 JS normalizeFolderName）。"""
    return str(value).strip().replace("\\", "_").replace("/", "_") if value else ""


def base_headers(cookie: str) -> Dict[str, str]:
    """天翼网页端基础请求头（对应 JS baseHeaders）。"""
    return {
        "User-Agent": USER_AGENT,
        "Accept": "application/json;charset=UTF-8",
        "Referer": f"{WEB_URL}/web/main/",
        "Cookie": str(cookie or ""),
    }


def _first_present(payload: Mapping[str, Any], keys: Sequence[str]) -> object:
    """取第一个「存在且非 null」的字段（对齐 JS 空值合并 ?? 语义）。"""
    for key in keys:
        if key in payload and payload[key] is not None:
            return payload[key]
    return None


def ensure_success_payload(payload: object, action: str) -> None:
    """校验接口业务成功标识，失败抛 CloudUploadError（对应 JS ensureSuccessPayload）。"""
    if not isinstance(payload, dict):
        raise CloudUploadError(f"{action} 返回格式异常")
    code_raw = _first_present(payload, ("res_code", "resCode", "code", "errorCode"))
    code = "" if code_raw is None else str(code_raw).strip()
    if code and code not in _SUCCESS_CODES:
        message = first_string(
            payload.get("msg"), payload.get("message"), payload.get("res_message"),
            payload.get("resMessage"), payload.get("errorMsg"), payload.get("errorMessage"),
            payload.get("desc"), payload.get("description"),
        )
        raise CloudUploadError(f"{action} 失败 code={code}" + (f" msg={message}" if message else ""))


# --- HTTP 基础层 ---


def _is_success_status(status: int) -> bool:
    """对齐 JS Response.ok（200-299）。"""
    return 200 <= int(status) < 300


async def _request_text(session: Any, method: str, url: str, *, headers: Optional[Mapping[str, str]] = None,
                        data: Optional[object] = None) -> Tuple[int, str]:
    """执行一次请求并返回 (status, text)；不做业务解析。"""
    async with session.request(method, url, headers=dict(headers or {}), data=data, allow_redirects=True) as resp:
        return int(getattr(resp, "status", 0) or 0), await resp.text()


def _js_payload_falsy(payload: object) -> bool:
    """对齐 JS 的 `!payload`：null/false/0/"" 视为非法；{} 与 [] 在 JS 中为真值。"""
    zero = isinstance(payload, (int, float)) and not isinstance(payload, bool) and float(payload) == 0.0
    return payload is None or payload is False or zero or (isinstance(payload, str) and payload == "")


async def request_open_api(
    session: Any,
    *,
    cookie: str,
    session_key: str,
    endpoint: str,
    method: str = "GET",
    query: Optional[Mapping[str, object]] = None,
    form: Optional[Mapping[str, object]] = None,
) -> Any:
    """openapi 站内接口请求（对应 JS requestOpenApi）。

    签名：GET 用 query，POST 用 query+form，再并上 Timestamp/AppKey，按 JS localeCompare 排序后 MD5；
    sessionKey 只拼 URL 查询串、不参与签名。非 2xx / JSON 假值抛 CloudUploadError；
    返回原样 JSON（列表等非字典交给后续 ensure_success_payload 报「返回格式异常」，与 JS 一致）。
    """
    query, form = dict(query or {}), dict(form or {})
    timestamp = str(now_ms())
    upper_method = str(method).upper()
    sign_params: Dict[str, object] = dict(query)
    if upper_method != "GET":
        sign_params.update(form)
    sign_params["Timestamp"] = timestamp
    sign_params["AppKey"] = APP_KEY
    signature = md5_signature(sign_params)

    url = append_query(f"{WEB_URL}{endpoint}", {**query, "sessionKey": session_key})
    headers = {
        **base_headers(cookie),
        "Sign-Type": "1",
        "Signature": signature,
        "Timestamp": timestamp,
        "AppKey": APP_KEY,
    }
    data: Optional[object] = None
    if upper_method != "GET":
        data = urlencode([(str(key), str(value)) for key, value in form.items() if value is not None])
        headers["Content-Type"] = "application/x-www-form-urlencoded; charset=UTF-8"

    status, text = await _request_text(session, upper_method, url, headers=headers, data=data)
    if not _is_success_status(status):
        raise CloudUploadError(f"请求失败 status={status} endpoint={endpoint} body={short_text(text)}")
    payload = parse_json_safe(text)
    if _js_payload_falsy(payload):
        raise CloudUploadError(f"响应非 JSON endpoint={endpoint} body={short_text(text)}")
    return payload


async def request_api_signed(
    session: Any,
    *,
    cookie: str,
    access_token: str,
    endpoint: str,
    query: Optional[Mapping[str, object]] = None,
) -> Any:
    """api.cloud.189.cn 签名请求（对应 JS requestApiSigned）：签名含 Timestamp/AccessToken，头带 Accesstoken。"""
    query = dict(query or {})
    timestamp = str(now_ms())
    sign_params: Dict[str, object] = dict(query)
    sign_params["Timestamp"] = timestamp
    sign_params["AccessToken"] = access_token
    url = append_query(f"{API_URL}{endpoint}", query)
    headers = {
        **base_headers(cookie),
        "Sign-Type": "1",
        "Signature": md5_signature(sign_params),
        "Timestamp": timestamp,
        "Accesstoken": str(access_token or ""),
    }
    status, text = await _request_text(session, "GET", url, headers=headers)
    if not _is_success_status(status):
        raise CloudUploadError(f"请求失败 status={status} endpoint={endpoint} body={short_text(text)}")
    payload = parse_json_safe(text)
    if _js_payload_falsy(payload):
        raise CloudUploadError(f"响应非 JSON endpoint={endpoint} body={short_text(text)}")
    return payload


async def request_json_get(session: Any, *, cookie: str, url: str, action: str = "requestJsonGet") -> Dict[str, Any]:
    """无签名 JSON GET（对应 JS requestJsonGet）。"""
    status, text = await _request_text(session, "GET", str(url or ""), headers=base_headers(cookie))
    if not _is_success_status(status):
        raise CloudUploadError(f"{action} 请求失败 status={status} body={short_text(text)}")
    payload = parse_json_safe(text)
    if not isinstance(payload, dict):
        raise CloudUploadError(f"{action} 返回格式异常 body={short_text(text)}")
    return payload


# --- 目录 / 文件列表 ---


def _list_files_query(parent_folder_id: object, page_num: int) -> Dict[str, str]:
    """listFiles.action 查询参数（字段与顺序同 JS）。"""
    return {
        "pageSize": str(PAGE_SIZE), "pageNum": str(page_num), "mediaType": "0",
        "folderId": str(parent_folder_id), "iconOption": "5",
        "orderBy": "lastOpTime", "descending": "true",
    }


def _file_list_ao(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """取 listFiles 响应里的 fileListAO 字典。"""
    value = payload.get("fileListAO")
    return value if isinstance(value, dict) else {}


def _total_count(file_list_ao: Mapping[str, Any]) -> float:
    """对齐 JS Number(fileListAO.count || 0)。"""
    return _js_number(_js_or(file_list_ao.get("count"), 0))


def _has_more_pages(page_num: int, total_count: float) -> bool:
    """对齐 JS 翻页判断：count<=0 或已到末页时停止。"""
    if not math.isfinite(total_count) or total_count <= 0:
        return False
    return page_num < max(1, int(math.ceil(total_count / PAGE_SIZE)))


async def _list_page(
    session: Any, *, cookie: str, session_key: str, parent_folder_id: object, page_num: int
) -> Dict[str, Any]:
    """拉取一页 listFiles 并做业务成功校验。"""
    payload = await request_open_api(
        session,
        cookie=cookie,
        session_key=session_key,
        endpoint="/api/open/file/listFiles.action",
        method="GET",
        query=_list_files_query(parent_folder_id, page_num),
    )
    ensure_success_payload(payload, "listFiles")
    return payload


async def list_folders(
    session: Any, *, cookie: str, session_key: str, parent_folder_id: object
) -> List[Dict[str, str]]:
    """列出子目录（对应 JS listFolders，最多翻 MAX_FOLDER_PAGES 页）。"""
    folders: List[Dict[str, str]] = []
    page_num = 1
    while page_num <= MAX_FOLDER_PAGES:
        payload = await _list_page(
            session, cookie=cookie, session_key=session_key,
            parent_folder_id=parent_folder_id, page_num=page_num,
        )
        file_list_ao = _file_list_ao(payload)
        folder_list = file_list_ao.get("folderList")
        folder_list = folder_list if isinstance(folder_list, list) else []
        for item in folder_list:
            if not isinstance(item, dict):
                continue
            folder_id = first_string(item.get("id"), item.get("folderId"), item.get("fileId"))
            folder_name = first_string(item.get("name"), item.get("folderName"), item.get("fileName"))
            if folder_id and folder_name:
                folders.append({"id": folder_id, "name": folder_name})
        if not folder_list or not _has_more_pages(page_num, _total_count(file_list_ao)):
            break
        page_num += 1
    return folders


async def list_files(
    session: Any, *, cookie: str, session_key: str, parent_folder_id: object
) -> List[Dict[str, object]]:
    """列出文件（对应 JS listFiles，最多翻 MAX_FILE_PAGES 页）。"""
    files: List[Dict[str, object]] = []
    page_num = 1
    while page_num <= MAX_FILE_PAGES:
        payload = await _list_page(
            session, cookie=cookie, session_key=session_key,
            parent_folder_id=parent_folder_id, page_num=page_num,
        )
        file_list_ao = _file_list_ao(payload)
        file_list = file_list_ao.get("fileList")
        file_list = file_list if isinstance(file_list, list) else []
        for item in file_list:
            if not isinstance(item, dict):
                continue
            file_id = first_string(item.get("id"), item.get("fileId"), item.get("fileID"))
            name = first_string(item.get("name"), item.get("fileName"))
            if not file_id or not name:
                continue
            files.append(
                {
                    "file_id": file_id,
                    "name": name,
                    "size": _js_floor_size(_js_or(item.get("size"), item.get("fileSize"), 0)),
                    "last_op_time": first_string(
                        item.get("lastOpTime"), item.get("lastUpdateTime"),
                        item.get("modifyDate"), item.get("createDate"),
                    ),
                }
            )
        if not file_list or not _has_more_pages(page_num, _total_count(file_list_ao)):
            break
        page_num += 1
    return files


# --- 目录创建 / 定位 ---


def _create_folder_candidate_defs(parent_folder_id: object, folder_name: str) -> List[Dict[str, object]]:
    """createFolderCandidates 候选请求列表（顺序与 JS 完全一致）。"""
    task_infos = json.dumps([{"fileName": folder_name, "isFolder": 1}], ensure_ascii=False, separators=(",", ":"))
    parent = str(parent_folder_id)
    create, batch = "/api/open/file/createFolder.action", "/api/open/batch/createBatchTask.action"
    mkdir_form = {"targetFolderId": parent, "taskInfos": task_infos}
    return [
        {"endpoint": create, "method": "POST", "form": {"folderName": folder_name, "parentFolderId": parent}},
        {"endpoint": create, "method": "POST", "form": {"name": folder_name, "parentFolderId": parent}},
        {"endpoint": create, "method": "POST", "form": {"folderName": folder_name, "folderId": parent}},
        {"endpoint": batch, "method": "POST", "form": {"type": "CREATE_FOLDER", **mkdir_form}},
        {"endpoint": batch, "method": "POST", "form": {"type": "MKDIR", **mkdir_form}},
    ]


async def create_folder_candidates(
    session: Any, *, cookie: str, session_key: str, parent_folder_id: object, folder_name: str
) -> List[Dict[str, object]]:
    """依次尝试 5 种建目录接口并逐条记录结果（对应 JS createFolderCandidates，不提前中断）。"""
    attempts: List[Dict[str, object]] = []
    for item in _create_folder_candidate_defs(parent_folder_id, folder_name):
        endpoint, method = str(item["endpoint"]), str(item["method"])
        form = dict(item["form"])  # type: ignore[arg-type]
        try:
            payload = await request_open_api(
                session, cookie=cookie, session_key=session_key,
                endpoint=endpoint, method=method, form=form,
            )
            ensure_success_payload(payload, f"createFolder:{endpoint}")
            attempts.append({"ok": True, "endpoint": endpoint, "method": method})
        except Exception as exc:  # noqa: BLE001 - 与 JS try/catch 一致：失败继续下一候选
            attempts.append(
                {"ok": False, "endpoint": endpoint, "method": method, "error": short_text(str(exc))}
            )
    return attempts


async def ensure_folder_path(
    session: Any, *, cookie: str, session_key: str, parts: Optional[Sequence[object]]
) -> Dict[str, object]:
    """确保云端目录路径存在，返回 {folder_id, trace}（对应 JS ensureFolderPath）。"""
    parent_folder_id = ROOT_FOLDER_ID
    trace: List[Dict[str, object]] = []
    for raw_part in parts or []:
        folder_name = normalize_folder_name(raw_part)
        if not folder_name:
            continue
        folders = await list_folders(
            session, cookie=cookie, session_key=session_key, parent_folder_id=parent_folder_id
        )
        found = next((item for item in folders if item.get("name") == folder_name), None)
        if found is None:
            attempts = await create_folder_candidates(
                session, cookie=cookie, session_key=session_key,
                parent_folder_id=parent_folder_id, folder_name=folder_name,
            )
            refreshed = await list_folders(
                session, cookie=cookie, session_key=session_key, parent_folder_id=parent_folder_id
            )
            found = next((item for item in refreshed if item.get("name") == folder_name), None)
            trace.append(
                {
                    "step": "ensure_folder", "parent_folder_id": parent_folder_id,
                    "folder_name": folder_name, "created": bool(found), "attempts": attempts,
                }
            )
        else:
            trace.append(
                {
                    "step": "ensure_folder", "parent_folder_id": parent_folder_id,
                    "folder_name": folder_name, "created": False, "found": True,
                }
            )
        if found is None or not found.get("id"):
            raise CloudUploadError(f"无法创建或定位目录: {folder_name}")
        parent_folder_id = str(found["id"])
    return {"folder_id": parent_folder_id, "trace": trace}


async def find_folder_path(
    session: Any, *, cookie: str, session_key: str, parts: Optional[Sequence[object]]
) -> Dict[str, object]:
    """只查找、不创建云端目录路径（对应 JS findFolderPath）。"""
    parent_folder_id = ROOT_FOLDER_ID
    trace: List[Dict[str, object]] = []
    for raw_part in parts or []:
        folder_name = normalize_folder_name(raw_part)
        if not folder_name:
            continue
        folders = await list_folders(
            session, cookie=cookie, session_key=session_key, parent_folder_id=parent_folder_id
        )
        found = next((item for item in folders if item.get("name") == folder_name), None)
        trace.append(
            {
                "step": "find_folder", "parent_folder_id": parent_folder_id,
                "folder_name": folder_name, "found": bool(found),
            }
        )
        if found is None or not found.get("id"):
            return {
                "ok": False, "folder_id": "", "trace": trace,
                "reason": "folder_not_found", "missing_name": folder_name,
            }
        parent_folder_id = str(found["id"])
    return {"ok": True, "folder_id": parent_folder_id, "trace": trace}


# --- RSA 公钥 ---


async def get_rsa_key(session: Any, *, cookie: str, access_token: str) -> Dict[str, str]:
    """获取上传加密用 RSA 公钥，返回 {pub_key, pk_id}（对应 JS getRsaKey 双链路回退）。"""
    attempts: List[Dict[str, object]] = []

    async def _cloud_unsigned() -> Dict[str, Any]:
        url = append_query(f"{WEB_URL}/api/security/generateRsaKey.action", {"noCache": str(now_ms())})
        return await request_json_get(session, cookie=cookie, url=url, action="generateRsaKey.cloud")

    async def _api_signed() -> Dict[str, Any]:
        return await request_api_signed(
            session, cookie=cookie, access_token=access_token, endpoint="/security/generateRsaKey.action"
        )

    for source, runner in (("cloud_unsigned", _cloud_unsigned), ("api_signed", _api_signed)):
        try:
            payload = await runner()
            ensure_success_payload(payload, f"generateRsaKey.{source}")
            data = _first_dict(payload.get("data"))
            pub_key = first_string(payload.get("pubKey"), data.get("pubKey"))
            pk_id = first_string(payload.get("pkId"), data.get("pkId"))
            if pub_key and pk_id:
                return {"pub_key": pub_key, "pk_id": pk_id}
            attempts.append({"source": source, "ok": False, "message": "响应缺少 pubKey/pkId"})
        except Exception as exc:  # noqa: BLE001 - 与 JS 一致：换链路继续
            attempts.append({"source": source, "ok": False, "message": short_text(str(exc))})
    raise CloudUploadError(f"RSA 公钥响应缺少 pubKey/pkId attempts={_json_compact(attempts)}")


# --- 上传：AES 参数 + HMAC 签名 + RSA 加密头 ---


async def upload_request(
    session: Any,
    *,
    cookie: str,
    access_token: str,
    session_key: str,
    rsa: Mapping[str, str],
    uri: str,
    form: Optional[Mapping[str, object]] = None,
) -> Dict[str, Any]:
    """天翼上传接口请求（对应 JS uploadRequest，协议细节与 Node 逐字节一致）。

    1) encryptSeed = 去横线 UUID 的前 16~31 位随机长度，aesKey = encryptSeed[:16]；
    2) form 拼 "k=v&k=v" 明文，AES-128-ECB/PKCS#7 加密成 hex 放 URL params；
    3) signText = SessionKey=..&Operate=GET&RequestURI=..&Date=..&params=<hex>，
       HMAC-SHA1(key=encryptSeed) 得 Signature；
    4) encryptSeed 用 RSA PKCS#1 v1.5 加密成 base64 放 EncryptionText，pk_id 放 PkId；
    5) 响应 code 必须为 "SUCCESS"。
    """
    request_date = str(now_ms())
    request_id = str(uuid.uuid4())
    encrypt_seed = uuid_no_dash()[: 16 + random.randint(0, 15)]
    aes_key = encrypt_seed[:16]

    form_text = "&".join(f"{key}={value}" for key, value in dict(form or {}).items())
    encrypted_params_hex = aes_128_ecb_encrypt_hex(form_text, aes_key)
    sign_text = (
        f"SessionKey={session_key}&Operate=GET&RequestURI={uri}"
        f"&Date={request_date}&params={encrypted_params_hex}"
    )
    headers = {
        **base_headers(cookie),
        "SessionKey": str(session_key or ""),
        "Signature": hmac_sha1_hex(sign_text, encrypt_seed),
        "X-Request-Date": request_date,
        "X-Request-ID": request_id,
        "EncryptionText": rsa_encrypt_base64(encrypt_seed, str(rsa.get("pub_key") or "")),
        "PkId": str(rsa.get("pk_id") or ""),
    }
    status, text = await _request_text(
        session, "GET", f"{UPLOAD_URL}{uri}?params={encrypted_params_hex}", headers=headers
    )
    if not _is_success_status(status):
        raise CloudUploadError(f"上传接口失败 status={status} uri={uri} body={short_text(text)}")
    payload = parse_json_safe(text)
    if payload is None:
        raise CloudUploadError(f"上传接口返回非 JSON uri={uri} body={short_text(text)}")
    if not isinstance(payload, dict):
        payload = {"_raw_data": payload}
    if str(payload.get("code") or "").strip() != "SUCCESS":
        message = first_string(payload.get("msg"), payload.get("message"), _json_compact(payload))
        raise CloudUploadError(f"上传接口业务失败 uri={uri} msg={message}")
    return payload


def parse_request_header_pairs(raw_header: object) -> Dict[str, str]:
    """解析上传分片 PUT 头（对应 JS parseRequestHeaderPairs，整体先 decodeURIComponent）。"""
    headers: Dict[str, str] = {}
    for pair in unquote(str(raw_header or "")).split("&"):
        if not pair:
            continue
        index = pair.find("=")
        if index <= 0:
            continue
        headers[str(pair[:index])] = str(pair[index + 1 :])
    return headers


async def upload_file_slices(
    session: Any,
    *,
    cookie: str,
    access_token: str,
    session_key: str,
    rsa: Mapping[str, str],
    local_file_path: str,
    parent_folder_id: object,
    remote_name: str = "",
    slice_size: int = DEFAULT_SLICE_SIZE,
) -> Dict[str, object]:
    """分片上传本地文件（对应 JS uploadFileSlices）：init -> 每片 getMultiUploadUrls+PUT -> commit。

    sliceMd5 规则同 JS：单分片 = 文件 MD5；多分片 = md5(各分片 MD5 大写 hex 以 "\\n" 连接)。
    """
    source_path = Path(str(local_file_path or ""))
    try:
        stat = source_path.stat()
    except OSError as exc:
        raise CloudUploadError(f"待上传文件无效: {exc}") from exc
    if not source_path.is_file():
        raise CloudUploadError("待上传文件无效")

    file_size = int(stat.st_size)
    chunk_size = max(int(MIN_SLICE_SIZE), int(slice_size or DEFAULT_SLICE_SIZE))
    chunk_count = max(1, int(math.ceil(file_size / chunk_size)))
    upload_meta = {"cookie": cookie, "access_token": access_token, "session_key": session_key, "rsa": rsa}

    init_payload = await upload_request(
        session,
        **upload_meta,
        uri="/person/initMultiUpload",
        form={
            "parentFolderId": str(parent_folder_id or ROOT_FOLDER_ID),
            "fileName": _js_encode_uri_component(remote_name or source_path.name),
            "fileSize": str(file_size),
            "sliceSize": str(chunk_size),
            "lazyCheck": "1",
        },
    )
    upload_file_id = first_string(
        _first_dict(init_payload.get("data")).get("uploadFileId"), init_payload.get("uploadFileId")
    )
    if not upload_file_id:
        raise CloudUploadError("初始化上传缺少 uploadFileId")

    part_md5_hex_upper: List[str] = []
    file_md5_hasher = hashlib.md5()
    with open(source_path, "rb") as file_handle:
        for part_number in range(1, chunk_count + 1):
            offset = (part_number - 1) * chunk_size
            size = min(chunk_size, file_size - offset)
            file_handle.seek(offset)
            chunk = file_handle.read(size)

            md5_bytes = hashlib.md5(chunk).digest()
            part_md5_hex_upper.append(md5_bytes.hex().upper())
            file_md5_hasher.update(chunk)

            url_payload = await upload_request(
                session,
                **upload_meta,
                uri="/person/getMultiUploadUrls",
                form={"partInfo": f"{part_number}-{base64.b64encode(md5_bytes).decode('ascii')}",
                      "uploadFileId": upload_file_id},
            )
            upload_data = _first_dict(_first_dict(url_payload.get("uploadUrls")).get(f"partNumber_{part_number}"))
            request_url = str(upload_data.get("requestURL") or "")
            if not request_url:
                raise CloudUploadError(f"上传分片 URL 缺失 part={part_number}")
            put_headers = {
                key: value
                for key, value in parse_request_header_pairs(upload_data.get("requestHeader") or "").items()
                if key.lower() not in _PUT_HEADER_BLOCKLIST
            }
            put_status, put_text = await _request_text(
                session, "PUT", request_url, headers=put_headers, data=chunk
            )
            if not _is_success_status(put_status):
                raise CloudUploadError(
                    f"分片上传失败 part={part_number} status={put_status} body={short_text(put_text)}"
                )

    file_md5 = file_md5_hasher.hexdigest()
    slice_md5 = file_md5 if file_size <= chunk_size else md5_hex("\n".join(part_md5_hex_upper))
    commit_payload = await upload_request(
        session,
        **upload_meta,
        uri="/person/commitMultiUploadFile",
        form={
            "uploadFileId": upload_file_id,
            "fileMd5": file_md5,
            "sliceMd5": slice_md5,
            "lazyCheck": "1",
            "opertype": "3",
        },
    )
    user_file_id = first_string(
        _first_dict(commit_payload.get("file")).get("userFileId"),
        _first_dict(commit_payload.get("data")).get("userFileId"),
        commit_payload.get("userFileId"),
    )
    return {
        "user_file_id": user_file_id,
        "file_size": file_size,
        "chunk_count": chunk_count,
        "upload_file_id": upload_file_id,
    }


# --- 下载 ---


def extract_download_url(payload: object) -> str:
    """从下载地址响应提取直链（对应 JS extractDownloadUrl，含 data 嵌套）。"""
    if not isinstance(payload, dict):
        return ""
    direct = first_string(payload.get("fileDownloadUrl"), payload.get("downloadUrl"), payload.get("url"))
    if direct:
        return direct
    data = _first_dict(payload.get("data"))
    return first_string(data.get("fileDownloadUrl"), data.get("downloadUrl"), data.get("url"))


async def get_cloud_file_download_url(
    session: Any, *, cookie: str, access_token: str, session_key: str, file_id: str
) -> str:
    """按 file_id 获取下载直链（对应 JS getCloudFileDownloadUrl 的四级回退）。"""
    file_id_text = str(file_id or "")

    async def _open_api(extra: Mapping[str, str]) -> Dict[str, Any]:
        return await request_open_api(
            session, cookie=cookie, session_key=session_key,
            endpoint="/api/open/file/getFileDownloadUrl.action",
            method="GET", query={"fileId": file_id_text, **extra},
        )

    async def _api_signed(extra: Mapping[str, str]) -> Dict[str, Any]:
        return await request_api_signed(
            session, cookie=cookie, access_token=access_token,
            endpoint="/open/file/getFileDownloadUrl.action",
            query={"fileId": file_id_text, **extra},
        )

    candidates = (
        lambda: _open_api({"dt": "1"}),
        lambda: _open_api({}),
        lambda: _api_signed({"dt": "1"}),
        lambda: _api_signed({}),
    )
    attempts: List[Dict[str, object]] = []
    for candidate in candidates:
        try:
            payload = await candidate()
            ensure_success_payload(payload, "getFileDownloadUrl")
            download_url = extract_download_url(payload)
            if download_url:
                return download_url
            attempts.append({"ok": False, "reason": "missing_url"})
        except Exception as exc:  # noqa: BLE001 - 与 JS 一致：失败换下一候选
            attempts.append({"ok": False, "reason": short_text(str(exc))})
    raise CloudUploadError(f"获取文件下载地址失败 attempts={_json_compact(attempts)}")


async def download_url_to_file(
    session: Any, *, cookie: str, download_url: str, local_file_path: str
) -> Dict[str, object]:
    """下载直链并落盘，返回 {local_file_path, file_size}（对应 JS downloadUrlToFile）。"""
    raw_target = str(local_file_path or "").strip()
    if not raw_target:
        raise CloudUploadError("本地下载路径无效")
    target_path = Path(raw_target).expanduser()
    if not target_path.is_absolute():
        target_path = Path.cwd() / target_path
    target_path = target_path.resolve()
    target_path.parent.mkdir(parents=True, exist_ok=True)

    async with session.request(
        "GET", str(download_url or ""), headers=base_headers(cookie), allow_redirects=True
    ) as resp:
        status = int(getattr(resp, "status", 0) or 0)
        content = getattr(resp, "content", None)
        if not _is_success_status(status) or content is None:
            try:
                body = await resp.text()
            except Exception:  # noqa: BLE001 - 错误响应读体失败不应掩盖原始错误
                body = ""
            raise CloudUploadError(f"下载失败 status={status} body={short_text(body)}")
        with open(target_path, "wb") as file_handle:
            async for chunk in content.iter_chunked(_DOWNLOAD_CHUNK_SIZE):
                if chunk:
                    file_handle.write(chunk)
    return {"local_file_path": str(target_path), "file_size": int(target_path.stat().st_size)}


# --- 会话与本地路径 ---


def _create_session(*, timeout_seconds: float) -> aiohttp.ClientSession:
    """创建 aiohttp 会话；优先复用 tianyi_client 的 TLS 上下文（SteamOS 证书链修复）。"""
    timeout = aiohttp.ClientTimeout(total=max(1.0, float(timeout_seconds or 60.0)))
    connector = None
    try:
        from tianyi_client import build_tls_context  # 延迟导入：避免与 tianyi_client 循环依赖

        connector = aiohttp.TCPConnector(ssl=build_tls_context())
    except Exception:  # pragma: no cover - 无 TLS 修复时退回 aiohttp 默认校验
        connector = None
    return aiohttp.ClientSession(timeout=timeout, connector=connector)


@asynccontextmanager
async def _session_scope(*, session: Optional[Any], timeout_seconds: float) -> AsyncIterator[Any]:
    """有注入会话则复用（不关闭），否则新建并在结束时关闭。"""
    if session is not None:
        yield session
        return
    created = _create_session(timeout_seconds=timeout_seconds)
    try:
        yield created
    finally:
        await created.close()


def _resolve_local_path(value: object) -> str:
    """本地路径规整：等价 JS path.resolve(String(p).trim())（相对路径基于 cwd）。"""
    raw = str(value or "").strip()
    if not raw:
        return ""
    path = Path(raw).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    try:
        return str(path.resolve())
    except OSError:  # pragma: no cover - resolve 极端路径兜底
        return str(path)


def _normalize_remote_folder(value: object) -> List[str]:
    """把 remote_folder / remote_folder_parts 规整成非空目录名列表（支持列表或 "/" 字符串）。"""
    if isinstance(value, str):
        raw_parts: Sequence[object] = value.split("/")
    elif isinstance(value, (list, tuple)):
        raw_parts = list(value)
    else:
        return []
    return [name for name in (normalize_folder_name(item) for item in raw_parts) if name]


def normalize_remote_folder_parts(value: object) -> List[str]:
    """把调用方的 remote_folder(_parts) 规整为「相对 CLOUD_SAVE_ROOT_FOLDER」的目录名列表。

    run_upload / run_list_versions 内部始终会先拼上 CLOUD_SAVE_ROOT_FOLDER；若调用方
    （例如 scripts/cloud_smoke.py 的 --folder 默认值 / 手写云端完整路径）传入的目录列表
    已包含根目录名，这里去掉开头的那一层，避免生成
    /freedeckCYCloudSaves/freedeckCYCloudSaves/... 这类重复层级。插件集成始终只传
    相对 game_key，行为保持不变。只去掉一层：["freedeckCYCloudSaves", "freedeckCYCloudSaves"]
    仍可显式定位历史上误建的嵌套同名目录。
    """
    parts = _normalize_remote_folder(value)
    if parts and parts[0].lower() == CLOUD_SAVE_ROOT_FOLDER.lower():
        parts = parts[1:]
    return parts


def cloud_folder_path(remote_folder: object) -> str:
    """返回远端目录的完整展示路径 /CLOUD_SAVE_ROOT_FOLDER[/相对目录...]（自动去重根目录）。"""
    parts = normalize_remote_folder_parts(remote_folder)
    suffix = "/".join(parts)
    return f"/{CLOUD_SAVE_ROOT_FOLDER}" + (f"/{suffix}" if suffix else "")


def _payload_dict(payload: object) -> Dict[str, object]:
    return dict(payload) if isinstance(payload, Mapping) else {}


# --- 编排：runUpload / runListVersions / runDownloadFile ---


async def run_upload(
    payload: Mapping[str, object],
    *,
    session: Optional[Any] = None,
    timeout_seconds: float = UPLOAD_TIMEOUT_SECONDS,
    slice_size: int = DEFAULT_SLICE_SIZE,
) -> Dict[str, object]:
    """上传编排（对应 JS runUpload）。

    payload: cookie / access_token / session_key / local_file_path /
    remote_folder_parts（列表或 "/" 字符串）/ remote_name（缺省取文件名）。
    返回: folder_id, cloud_path, remote_name, user_file_id, file_size, chunk_count, ensure_trace。
    """
    data = _payload_dict(payload)
    cookie = str(data.get("cookie") or "").strip()
    access_token = str(data.get("access_token") or "").strip()
    session_key = str(data.get("session_key") or "").strip()
    local_file_path = _resolve_local_path(data.get("local_file_path"))
    remote_name = str(data.get("remote_name") or "").strip()
    if not remote_name and local_file_path:
        remote_name = Path(local_file_path).name
    remote_folder_parts = normalize_remote_folder_parts(data.get("remote_folder_parts"))

    if not cookie:
        raise CloudUploadError("缺少 cookie")
    if not access_token:
        raise CloudUploadError("缺少 access_token")
    if not session_key:
        raise CloudUploadError("缺少 session_key")
    if not local_file_path or not os.path.isfile(local_file_path):
        raise CloudUploadError("待上传文件不存在")

    async with _session_scope(session=session, timeout_seconds=timeout_seconds) as active_session:
        folder_info = await ensure_folder_path(
            active_session, cookie=cookie, session_key=session_key,
            parts=[CLOUD_SAVE_ROOT_FOLDER, *remote_folder_parts],
        )
        rsa = await get_rsa_key(active_session, cookie=cookie, access_token=access_token)
        upload_info = await upload_file_slices(
            active_session,
            cookie=cookie, access_token=access_token, session_key=session_key, rsa=rsa,
            local_file_path=local_file_path,
            parent_folder_id=folder_info.get("folder_id") or ROOT_FOLDER_ID,
            remote_name=remote_name, slice_size=slice_size,
        )

    folder_suffix = "/".join(remote_folder_parts)
    cloud_path = f"/{CLOUD_SAVE_ROOT_FOLDER}/" + (f"{folder_suffix}/" if folder_suffix else "") + remote_name
    return {
        "folder_id": str(folder_info.get("folder_id") or ""),
        "cloud_path": cloud_path,
        "remote_name": remote_name,
        "user_file_id": str(upload_info.get("user_file_id") or ""),
        "file_size": int(upload_info.get("file_size") or 0),
        "chunk_count": int(upload_info.get("chunk_count") or 0),
        "ensure_trace": list(folder_info.get("trace") or []),
    }


def _read_list_payload(
    payload: Mapping[str, object], *, require_session_key: bool
) -> Tuple[str, str, List[str]]:
    """校验并读取列版本 payload，返回 (cookie, session_key, remote_folder_parts)。"""
    data = _payload_dict(payload)
    cookie = str(data.get("cookie") or "").strip()
    session_key = str(data.get("session_key") or "").strip()
    if not cookie:
        raise CloudUploadError("缺少 cookie")
    if require_session_key and not session_key:
        raise CloudUploadError("缺少 session_key")
    return cookie, session_key, normalize_remote_folder_parts(data.get("remote_folder_parts"))


async def _list_folder_impl(
    session: Any, *, cookie: str, session_key: str, remote_folder_parts: Sequence[str]
) -> Dict[str, object]:
    """定位云端目录并返回目录下全部文件（不做 .7z 过滤；list_versions 与诊断共用）。

    返回 {exists, folder_id, files, trace}；目录不存在时另带 reason 且 files=[]。
    """
    folder_result = await find_folder_path(
        session, cookie=cookie, session_key=session_key,
        parts=[CLOUD_SAVE_ROOT_FOLDER, *remote_folder_parts],
    )
    trace = list(folder_result.get("trace") or [])
    if not folder_result.get("ok"):
        return {
            "exists": False, "folder_id": "", "files": [], "trace": trace,
            "reason": str(folder_result.get("reason") or "folder_not_found"),
        }
    folder_id = str(folder_result.get("folder_id") or "")
    files = await list_files(session, cookie=cookie, session_key=session_key, parent_folder_id=folder_id)
    return {"exists": True, "folder_id": folder_id, "files": files, "trace": trace}


async def _list_versions_impl(
    session: Any, *, cookie: str, session_key: str, remote_folder_parts: Sequence[str]
) -> Dict[str, object]:
    """列版本实现（对应 JS runListVersions 主体，不做入参校验）：只保留 .7z 存档。"""
    result = await _list_folder_impl(
        session, cookie=cookie, session_key=session_key, remote_folder_parts=remote_folder_parts
    )
    files = result.get("files")
    files = files if isinstance(files, list) else []
    archives = [item for item in files if str(item.get("name") or "").lower().endswith(".7z")]
    return {**result, "files": archives}


async def run_list_versions(
    payload: Mapping[str, object],
    *,
    session: Optional[Any] = None,
    timeout_seconds: float = LIST_TIMEOUT_SECONDS,
) -> Dict[str, object]:
    """列云端版本编排（对应 JS runListVersions），返回 exists/folder_id/files/trace。"""
    cookie, session_key, remote_folder_parts = _read_list_payload(payload, require_session_key=True)
    async with _session_scope(session=session, timeout_seconds=timeout_seconds) as active_session:
        return await _list_versions_impl(
            active_session, cookie=cookie, session_key=session_key,
            remote_folder_parts=remote_folder_parts,
        )


def _read_download_payload(payload: Mapping[str, object], *, require_session_key: bool) -> Dict[str, str]:
    """校验并读取下载 payload（校验顺序与 JS runDownloadFile 一致）。"""
    data = _payload_dict(payload)
    cookie = str(data.get("cookie") or "").strip()
    access_token = str(data.get("access_token") or "").strip()
    session_key = str(data.get("session_key") or "").strip()
    file_id = str(data.get("file_id") or "").strip()
    local_file_path = str(data.get("local_file_path") or "").strip()
    if not cookie:
        raise CloudUploadError("缺少 cookie")
    if not access_token:
        raise CloudUploadError("缺少 access_token")
    if require_session_key and not session_key:
        raise CloudUploadError("缺少 session_key")
    if not file_id:
        raise CloudUploadError("缺少 file_id")
    if not local_file_path:
        raise CloudUploadError("缺少 local_file_path")
    return {"cookie": cookie, "access_token": access_token, "session_key": session_key,
            "file_id": file_id, "local_file_path": local_file_path}


async def _download_file_impl(
    session: Any, *, cookie: str, access_token: str, session_key: str, file_id: str, local_file_path: str
) -> Dict[str, object]:
    """下载实现：取直链 + 落盘（对应 JS runDownloadFile 主体）。"""
    download_url = await get_cloud_file_download_url(
        session, cookie=cookie, access_token=access_token, session_key=session_key, file_id=file_id
    )
    file_info = await download_url_to_file(
        session, cookie=cookie, download_url=download_url, local_file_path=local_file_path
    )
    return {"file_id": file_id, "download_url": download_url, **file_info}


async def run_download_file(
    payload: Mapping[str, object],
    *,
    session: Optional[Any] = None,
    timeout_seconds: float = DOWNLOAD_TIMEOUT_SECONDS,
) -> Dict[str, object]:
    """下载编排（对应 JS runDownloadFile），返回 file_id/download_url/local_file_path/file_size。"""
    values = _read_download_payload(payload, require_session_key=True)
    async with _session_scope(session=session, timeout_seconds=timeout_seconds) as active_session:
        return await _download_file_impl(active_session, **values)


# --- JS stdin/stdout 契约：run_action ---


async def run_action(
    payload: Optional[Mapping[str, object]] = None,
    *,
    session: Optional[Any] = None,
    timeout_seconds: Optional[float] = None,
) -> Dict[str, object]:
    """等价 JS 脚本 stdin JSON -> stdout JSON 契约，便于上层平滑切换。

    输入 {"action": "upload"|"list_versions"|"download_file", ...}；
    输出成功 {"ok": True, "data": ...}，失败 {"ok": False, "error": str, "diagnostics": {...}}。
    """
    data = _payload_dict(payload)
    action = str(data.get("action") or "upload").strip().lower() or "upload"
    try:
        if action == "upload":
            result = await run_upload(
                data, session=session, timeout_seconds=timeout_seconds or UPLOAD_TIMEOUT_SECONDS
            )
        elif action == "list_versions":
            result = await run_list_versions(
                data, session=session, timeout_seconds=timeout_seconds or LIST_TIMEOUT_SECONDS
            )
        elif action == "download_file":
            result = await run_download_file(
                data, session=session, timeout_seconds=timeout_seconds or DOWNLOAD_TIMEOUT_SECONDS
            )
        else:
            raise CloudUploadError(f"不支持的 action: {action}")
        return {"ok": True, "data": result}
    except Exception as exc:  # noqa: BLE001 - 与 JS 最终 catch 一致：转成 JSON 信封
        diagnostics = {"error_type": type(exc).__name__, "message": short_text(str(exc))}
        return {"ok": False, "error": diagnostics["message"], "diagnostics": diagnostics}


# --- 上层集成入口（结果字段与 Node 版对齐） ---


async def upload_archive(
    cookie: str,
    access_token: str,
    session_key: str,
    local_path: str,
    remote_folder: Union[str, Sequence[object], None],
    remote_name: Optional[str] = None,
    *,
    timeout: float = UPLOAD_TIMEOUT_SECONDS,
    session: Optional[Any] = None,
    slice_size: int = DEFAULT_SLICE_SIZE,
) -> Dict[str, object]:
    """上传本地压缩包到天翼云盘指定目录（对应 JS upload action 的 data 结果）。

    remote_folder 可为目录名列表（["games","g1"]）或 "/" 分隔字符串；目录层级自动补齐。
    remote_name 缺省取本地文件名。返回字段同 run_upload / Node 版 data。
    """
    return await run_upload(
        {
            "cookie": cookie,
            "access_token": access_token,
            "session_key": session_key,
            "local_file_path": local_path,
            "remote_folder_parts": normalize_remote_folder_parts(remote_folder),
            "remote_name": remote_name or "",
        },
        session=session,
        timeout_seconds=timeout,
        slice_size=slice_size,
    )


async def list_archives(
    cookie: str,
    access_token: str,
    remote_folder: Union[str, Sequence[object], None],
    session_key: str = "",
    *,
    timeout: float = LIST_TIMEOUT_SECONDS,
    session: Optional[Any] = None,
) -> List[Dict[str, object]]:
    """列出云端目录下的 .7z 存档版本，返回 files 列表（对应 JS list_versions 的 files）。

    access_token 保留以对齐上层调用签名（列目录只需 cookie）；session_key 为空时仍会带
    cookie 会话请求，上层能拿到 session_key 时建议传入。目录不存在返回空列表。
    """
    del access_token  # 列目录不需要 accessToken；保留参数以对齐集成签名。
    parts = normalize_remote_folder_parts(remote_folder)
    normalized_cookie = str(cookie or "").strip()
    if not normalized_cookie:
        raise CloudUploadError("缺少 cookie")
    async with _session_scope(session=session, timeout_seconds=timeout) as active_session:
        result = await _list_versions_impl(
            active_session, cookie=normalized_cookie,
            session_key=str(session_key or "").strip(), remote_folder_parts=parts,
        )
    files = result.get("files")
    return list(files) if isinstance(files, list) else []


async def list_cloud_files(
    cookie: str,
    access_token: str,
    remote_folder: Union[str, Sequence[object], None],
    session_key: str = "",
    *,
    timeout: float = LIST_TIMEOUT_SECONDS,
    session: Optional[Any] = None,
) -> Dict[str, object]:
    """列出云端目录下的全部文件（不做 .7z 过滤），返回 exists/folder_id/files/trace/reason。

    仅供诊断 / 真机冒烟工具展示服务端真实内容（例如 .bin 冒烟文件）；插件的「云存档版本
    列表」仍应使用 list_archives（保留 .7z 过滤，与 Node 版 runListVersions 契约一致）。
    """
    del access_token  # 列目录不需要 accessToken；保留参数以对齐集成签名。
    parts = normalize_remote_folder_parts(remote_folder)
    normalized_cookie = str(cookie or "").strip()
    if not normalized_cookie:
        raise CloudUploadError("缺少 cookie")
    async with _session_scope(session=session, timeout_seconds=timeout) as active_session:
        return await _list_folder_impl(
            active_session, cookie=normalized_cookie,
            session_key=str(session_key or "").strip(), remote_folder_parts=parts,
        )


async def download_archive(
    cookie: str,
    access_token: str,
    file_id: str,
    local_path: str,
    session_key: str = "",
    *,
    timeout: float = DOWNLOAD_TIMEOUT_SECONDS,
    session: Optional[Any] = None,
) -> Dict[str, object]:
    """按 file_id 下载云端存档到本地路径（对应 JS download_file action 的 data 结果）。

    返回 {file_id, download_url, local_file_path, file_size}。session_key 为空时仍会尝试
    （先 cookie 的 openapi 链路、再 api 签名链路）。
    """
    values = _read_download_payload(
        {
            "cookie": cookie, "access_token": access_token, "session_key": session_key,
            "file_id": file_id, "local_file_path": local_path,
        },
        require_session_key=False,
    )
    async with _session_scope(session=session, timeout_seconds=timeout) as active_session:
        return await _download_file_impl(active_session, **values)


__all__ = [
    "CloudUploadError", "WEB_URL", "API_URL", "UPLOAD_URL", "APP_KEY", "ROOT_FOLDER_ID",
    "DEFAULT_SLICE_SIZE", "MIN_SLICE_SIZE", "USER_AGENT", "CLOUD_SAVE_ROOT_FOLDER",
    "MAX_FOLDER_PAGES", "MAX_FILE_PAGES", "PAGE_SIZE", "UPLOAD_TIMEOUT_SECONDS",
    "LIST_TIMEOUT_SECONDS", "DOWNLOAD_TIMEOUT_SECONDS", "now_ms", "short_text", "append_query",
    "parse_json_safe", "first_string", "normalize_folder_name", "normalize_remote_folder_parts",
    "cloud_folder_path", "base_headers",
    "ensure_success_payload", "request_open_api", "request_api_signed", "request_json_get",
    "list_folders", "list_files", "create_folder_candidates", "ensure_folder_path", "find_folder_path",
    "get_rsa_key", "upload_request", "parse_request_header_pairs", "upload_file_slices",
    "extract_download_url", "get_cloud_file_download_url", "download_url_to_file", "run_upload",
    "run_list_versions", "run_download_file", "run_action", "upload_archive", "list_archives",
    "list_cloud_files", "download_archive",
]
