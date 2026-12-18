# 天翼云盘上传 / 分享协议对照（CLOUD_UPLOAD_PROTOCOL，P1.4 Node→Python 执行规格）

> 状态：**P1.4 wave-1 已完成纯 Python 模块**（`py_modules/cloud_crypto.py`、`py_modules/tianyi_cloud_upload.py`、
> `py_modules/tianyi_share_resolver.py`），Node 实现保留为回退；`py_modules/tianyi_client.py` 的切流集成属于后续 wave，
> 本文给出其精确契约与建议开关。
>
> 基线：`main @ 783d73c`（v0.46.0，工作区干净）。本文**只读**对照现有代码写成，不修改任何代码；
> 文中 Node 行号锚定 `py_modules/node_fallback/*.js` 上述基线版本；`tianyi_client.py` 行号锚定基线；wave-1 新模块仍在并行迭代，
> 因此各节只按**函数名**引用新模块，不写其行号（会漂移）。
>
> 目标读者：实现/评审「去掉 Node 依赖」的工程师，以及需要对照协议排查线上失败（签名、分片、目录、分享）的维护者。

---

## 0. TL;DR

| 事项 | 结论 |
| --- | --- |
| Node 入口 | `py_modules/node_fallback/tianyi_cloud_upload.js`（ESM，3 个 action：`upload` / `list_versions` / `download_file`）、`py_modules/node_fallback/tianyi_cloud_upload.cjs`（CommonJS，**只有 `upload`**）、`py_modules/node_fallback/tianyi_share_resolver.js`（分享解析兜底） |
| 子进程契约 | stdin 一行 JSON → stdout 一行 JSON；云上传 `{ok:true,data}` / `{ok:false,error,diagnostics}`（失败进程退出码 1）；分享解析失败**退出码仍为 0**，只看 `ok` 字段 |
| 现行 Python 织入点 | `py_modules/tianyi_client.py`：`_invoke_cloud_helper_via_js()` / `_resolve_share_via_js()` 启动 Node；公开 API 为 `upload_archive_to_cloud` / `list_cloud_archives` / `download_cloud_archive` / `resolve_share` |
| 纯 Python 替代 | `cloud_crypto.py`（AES-128-ECB / RSA PKCS#1 v1.5 / MD5 / HMAC-SHA1 / uuid，纯 stdlib）、`tianyi_cloud_upload.py`（云盘 3 个 action + 分步函数）、`tianyi_share_resolver.py`（分享兜底链路 + JS 兼容信封） |
| 最容易做错的三点 | ① MD5 签名参数排序必须复刻 JS `localeCompare`（**不是** Python `sorted()` 码点序）；② 上传域 `uploadRequest` 的 AES 明文是**未 URL 编码**的 `k=v&k=v`；③ 分片 `sliceMd5` 规则（单分片=文件 MD5；多分片=各分片**大写** hex 以 `\n` 连接后再 MD5） |
| 验证手段 | 离线固定向量（见附录 B，已用 Node v24.21.0 与 Python 模块双向核对）、`tests/test_cloud_crypto.py`、`tests/test_cloud_upload_py.py`、`tests/test_share_resolver_py.py`（合计 229 例，写作时 223 passed / 6 skipped；并行任务仍会更新） |

---

## 1. 现状调用链

### 1.1 公开 Python API（对外契约，**不能变**）

| 公开函数（`tianyi_client.py`） | 行 | 作用 | 底层现状 |
| --- | --- | --- | --- |
| `upload_archive_to_cloud(*, cookie, local_file_path, remote_folder_parts, remote_name)` | 2148 | 上传本地存档包到 `freedeckCYCloudSaves/<parts>` | `fetch_access_token` + `fetch_session_key` + `_upload_archive_via_js`（Node `upload`） |
| `list_cloud_archives(*, cookie, remote_folder_parts)` | 2185 | 列出云端目录下 `.7z` 版本 | `fetch_access_token` + `fetch_session_key` + `_invoke_cloud_helper_via_js(action="list_versions")` |
| `download_cloud_archive(*, cookie, file_id, local_file_path)` | 2236 | 按 `file_id` 下载到本地 | `fetch_access_token` + `fetch_session_key` + `_invoke_cloud_helper_via_js(action="download_file")` |
| `resolve_share(share_url, cookie, *, target_name="", max_pages=40)` | 1101 | 分享解析（纯 Python 主链路 + Node 兜底） | 主链路 Python；仅当 `shareId` 仍缺失或 `listShareDir` 失败时调 `_resolve_share_via_js` |

上游调用方：`cloud_save_flow.py`（上传）、`cloud_path_flow.py`（列版本/下载）、`cloud_save_restore_flow.py`（列版本）、
`install_flow.py`（`resolve_share` / `fetch_access_token` / `fetch_download_url`）；`tianyi_service.py` 对上述函数做 re-export。
HTTP 面（`tianyi_http.py`）只暴露服务层 RPC（`/api/tianyi/cloud-save/upload/start` 等），不直接触 Node。

### 1.2 Node 子进程契约

**云上传**（`tianyi_cloud_upload.js` 892–916 行）：

```text
stdin : {"action":"upload"|"list_versions"|"download_file", ...其余字段}
stdout: 成功 {"ok":true,"data":{...}}
        失败 {"ok":false,"error":"<message>","diagnostics":{"error_type":"Error","message":"<message>"}}
退出码: 成功 0；失败 1（Node 侧仍会先写出 JSON 再置 exitCode=1）
```

**分享解析**（`tianyi_share_resolver.js` 374–397 行）：

```text
stdin : {"share_url":"https://cloud.189.cn/t/<code>[?pwd=..]","cookie":"<cookie>"}
stdout: {"ok":true,"data":{"share_code","share_id","pwd","files":[...]},"diagnostics":{"attempts":[...]}}
        或 {"ok":false,"error":"<code>",[diagnostics]}；stdin 非法 JSON 时 {"ok":false,"error":"stdin_json_invalid"}
退出码: 恒 0（除进程崩溃外）；Python 侧只看 {"ok":...}，不能用退出码判失败
```

**Python 侧调用参数**（`_invoke_cloud_helper_via_js` 2022–2117、`_resolve_share_via_js` 746–833）：

| 项 | 值 |
| --- | --- |
| Node 可执行文件 | `FREEDECKCY_NODE_BIN` > `defaults/runtime/node/<arch>/bin/node` > `defaults/node/<arch>/bin/node` > `defaults/node/bin/node` > `shutil.which("node")`；找不到抛 `TianyiApiError("未找到 node 运行时…")` |
| 脚本路径 | `DECKY_PLUGIN_DIR/py_modules/node_fallback/...` 优先，再 `py_modules/../py_modules/node_fallback/...`（相对插件根的同一路径）；找到后若不可执行会 `chmod 755`；找不到分别抛「JS 云上传脚本不存在」/「JS 解析器不存在」 |
| 环境变量清洗 | 继承父环境；`LD_LIBRARY_PATH_ORIG` 存在则恢复为 `LD_LIBRARY_PATH` 否则删除；删除 `PYTHONHOME`/`PYTHONPATH`/`_MEIPASS2`；`PATH` 为空时补 `/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin` |
| 超时 | 分享解析 28 s；云上传 360 s；列版本 180 s；下载 600 s |
| 结果处理 | 退出码非 0 **且** stdout 为空 → 抛「执行失败」；stdout 非空则解析 JSON；`ok=false` → 抛 `TianyiApiError(error, diagnostics=...)`；`data` 非 dict → 抛「缺少 data」 |

### 1.3 JS 文件选择与 action 支持矩阵

`_get_js_cloud_upload_path()` 按 `("py_modules","node_fallback","tianyi_cloud_upload.js")` → `("py_modules","node_fallback","tianyi_cloud_upload.cjs")` 顺序**只按文件是否存在**择一（`.js` 存在就绝不用 `.cjs`；ESM 启动失败也不降级，已知问题见 `docs/ARCHITECTURE.md` 第 12 条）。

| action | `.js`（ESM） | `.cjs`（CommonJS） | 纯 Python 模块 |
| --- | --- | --- | --- |
| `upload` | ✅ | ✅ | ✅ `run_upload` / `upload_archive` |
| `list_versions` | ✅ | ❌ 抛「不支持的 action: list_versions」 | ✅ `run_list_versions` / `list_archives` |
| `download_file` | ✅ | ❌ 抛「不支持的 action: download_file」 | ✅ `run_download_file` / `download_archive` |

> 参考实现：`tianyi_cloud_upload.cjs` 的 `run()` 只调用 `runUpload`（657–670 行），没有 `listFiles` / `findFolderPath` /
> 下载相关函数——这是 Python 纯实现不需要兼容的历史包袱。

---

## 2. 常量与主机

| 常量 | 值 | 用途 |
| --- | --- | --- |
| `WEB_URL` | `https://cloud.189.cn` | 网页/openapi 站内接口（listFiles、createFolder、getFileDownloadUrl(open)…） |
| `API_URL` | `https://api.cloud.189.cn` | 手机/API 域名签名接口（requestApiSigned、ssoH5、getSessionForPC） |
| `UPLOAD_URL` | `https://upload.cloud.189.cn` | 上传域（initMultiUpload / getMultiUploadUrls / commitMultiUploadFile） |
| `APP_KEY` | `600100422` | openapi 的 MD5 签名因子 + 请求头 |
| `ROOT_FOLDER_ID` | `-11` | 根目录 ID（`ensureFolderPath`/`findFolderPath` 起点） |
| `DEFAULT_SLICE_SIZE` | `10 * 1024 * 1024` | 分片大小；实际 `chunkSize = max(1 MiB, sliceSize)` |
| `USER_AGENT`（云上传） | `Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.6478.183 Safari/537.36` | 云上传/下载/分享 Python 主链路同一 UA |
| `USER_AGENT`（Node 分享解析器） | `... Chrome/126.0.0.0 Safari/537.36` | **与上面不同**；纯 Python 分享模块已按此复刻 |
| 云存档根目录 | `freedeckCYCloudSaves` | 所有上传/列版本路径的第一级目录（硬编码，见 `runUpload` 777 行） |

固定分页参数：`pageSize=60`、`mediaType=0`、`iconOption=5`、`orderBy=lastOpTime`、`descending=true`；
目录列表最多翻 20 页（`listFolders`），文件列表最多翻 30 页（`listFiles`）。

---

## 3. 通用签名与加密原语

> 纯 Python 实现位于 `py_modules/cloud_crypto.py`；所有固定向量见 [附录 B](#附录-b参考向量已验证)
> 与 `tests/test_cloud_crypto.py`（含可选 Node 对拍用例，Node 不在 PATH 时跳过）。

### 3.1 MD5 签名 `md5Signature(params)` —— ⚠️ 排序语义是关键

Node（`tianyi_cloud_upload.js` 35–40）：

1. 过滤掉值为 `undefined`/`null` 的项（**保留空串 `""`**）；
2. 按参数名 `String.prototype.localeCompare` 排序（ICU 默认 collation：**主排序忽略大小写**，主排序相同才区分大小写且小写在前）；
3. 拼接为 `k=v&k=v…`（值按 JS 模板字符串/`String()` 规则，布尔为 `true`/`false`）；
4. `MD5(UTF-8(signText))`，小写 hex。

**不能**用 Python 默认 `sorted()`（码点序）替代：例如 `Timestamp`（T=0x54）在码点序里排在 `descending`（d=0x64）之前，
而 `localeCompare` 里 `descending` 在前。已实测 `en-US`/`zh-CN`/`de-DE`/`tr-TR` 对这些实际参数名的顺序一致；
签名参数名只含 ASCII 字母/数字，无大小写仅异名冲突。推荐实现（已落地）：

```python
entries.sort(key=lambda kv: (kv[0].lower(), tuple(0 if c == c.lower() else 1 for c in kv[0]), kv[0]))
```

实际调用点的排序结果（用于对标/单测）：

| 调用 | 参与签名参数 | localeCompare 顺序 | 参考签名（Timestamp=1700000000000） |
| --- | --- | --- | --- |
| openapi GET `listFiles` | 7 个查询参数 + `Timestamp` + `AppKey` | `AppKey, descending, folderId, iconOption, mediaType, orderBy, pageNum, pageSize, Timestamp` | `c2665d29e12481e25c1fa25923f17dd2` |
| openapi POST `createFolder` | form 字段 + `Timestamp` + `AppKey` | `AppKey, folderName, parentFolderId, Timestamp` | `38479e1c117f857d74a6d4e604acabc7` |
| apiSigned `getFileDownloadUrl`（`dt=1`） | `fileId, dt` + `Timestamp` + `AccessToken` | `AccessToken, dt, fileId, Timestamp` | `b9c06197f5dc7025d754b13b4d5d96a4` |
| apiSigned `generateRsaKey` | `Timestamp` + `AccessToken` | `AccessToken, Timestamp` | `106fcf81761dfeb2e0902497d4e31804` |

> 注意：`sessionKey` 只拼在 URL 查询串里，**不参与签名**（见 §4.1）。

### 3.2 HMAC-SHA1 `hmacSha1Hex(text, key)`

`hex(HMAC-SHA1(key=UTF8(encryptSeed), msg=UTF8(signText)))`，小写；签名文本见 §5.4。
参数顺序是 text 在前、key 在后（Node 内部 `createHmac(key)` 构造）。参考向量见附录 B.2。

### 3.3 AES-128-ECB + PKCS#7 `aesEncryptHex(data, key16)`

`crypto.createCipheriv("aes-128-ecb", UTF8(key16), null)` + 自动填充。等价 Python：
`AES-128-ECB(PKCS#7(UTF8(data)))`，输出小写 hex。PKCS#7 **总是填充**（明文已是 16 倍数时补一整块 `0x10`）。
仅加密方向，无 IV、无解密需求。FIPS-197 与 PKCS#7 参考向量见附录 B.3。

### 3.4 RSA PKCS#1 v1.5 `rsaEncryptBase64(text, pubKey)`

Node 把服务端 `pubKey` 包成 PEM：`-----BEGIN PUBLIC KEY-----\n<pubKey>\n-----END PUBLIC KEY-----`，
再用 `crypto.publicEncrypt({padding: RSA_PKCS1_PADDING})`。要点：

- 天翼 `generateRsaKey.action` 返回的 `pubKey` 是 **SubjectPublicKeyInfo(DER) 的 base64 文本**（可能带换行/空白）；
  纯 Python 实现需自带最小 DER 解析：`SEQUENCE{ SEQUENCE{OID 1.2.840.113549.1.1.1, NULL}, BIT STRING{0x00, SEQUENCE{INTEGER n, INTEGER e}} }`；
  也兼容裸 PKCS#1 `RSAPublicKey` 和完整 PEM（`cloud_crypto._decode_public_key_der`）。
- 加密：`k=(n.bit_length()+7)//8`；`EM = 0x00 || 0x02 || PS || 0x00 || M`，`PS` 为 `k-3-len(M)` 个**非零随机字节**（≥8）；
  `c = pow(int(EM), e, n)`；输出 `c.to_bytes(k,"big")` 的标准 base64。**每次加密结果不同**（随机填充），
  只能按“解密回原文”验证（附录 B.4 给了测试私钥）。
- 明文为 `encryptSeed`（长度 16–31 的 hex 字符串）；要容纳最长 31 字节明文，模数字节数需 `k ≥ 31+11 = 42`（≥336-bit），
  实际天翼公钥为 1024/2048-bit，远大于下限。

### 3.5 UUID / 随机种子

| 用途 | Node | Python 等价 |
| --- | --- | --- |
| `X-Request-ID` | `crypto.randomUUID()`（**带横线**的 UUID v4 字符串） | `str(uuid.uuid4())` |
| `encryptSeed` | `uuidNoDash().slice(0, 16 + floor(Math.random()*16))` → 32 位无横线 hex 截成 **16–31 位** | `uuid.uuid4().hex[:16 + random.randint(0,15)]` |
| `aesKey` | `encryptSeed.slice(0,16)` | `encryptSeed[:16]` |

---

## 4. HTTP 层（openapi / api 签名 / 无签名 GET）

### 4.1 `requestOpenApi` —— 网页站内 openapi（`tianyi_cloud_upload.js` 127–176）

- URL：`WEB_URL + endpoint`，query = 业务参数 + **`sessionKey`**（`appendQuery` 语义：`undefined/null/""` 跳过，同名覆盖）。
- 签名：`signParams = query`（GET）或 `{...query, ...form}`（POST）+ `Timestamp=<ms>` + `AppKey=600100422`；
  `Signature = md5Signature(signParams)`。**sessionKey 不参与签名**。
- 请求头（在 `baseHeaders` 之上）：

```text
User-Agent: <云上传 UA>
Accept: application/json;charset=UTF-8
Referer: https://cloud.189.cn/web/main/
Cookie: <cookie>
Sign-Type: 1
Signature: <md5 hex>
Timestamp: <ms 字符串>
AppKey: 600100422
# POST 追加：
Content-Type: application/x-www-form-urlencoded; charset=UTF-8
```

- 方法：GET 参数全在 URL；POST 参数放 `application/x-www-form-urlencoded` 表单体（body 也参与签名）。
- 响应：HTTP `200–299`（Node `resp.ok`）→ `JSON.parse`；非 2xx 抛
  `请求失败 status=<s> endpoint=<e> body=<前320字符>`；非 JSON 抛 `响应非 JSON endpoint=<e> body=...`。
- 业务成功判定：`ensureSuccessPayload`——`res_code ?? resCode ?? code ?? errorCode` 取到值且不在
  `{"0","SUCCESS","success"}` 时抛 `<action> 失败 code=<code>[ msg=<msg>]`（code 缺失视为成功）。

### 4.2 `requestApiSigned` —— `api.cloud.189.cn` 签名 GET（178–213）

- URL = `API_URL + endpoint` + query（query 里**不含** accessToken）。
- 签名：`signParams = query + Timestamp + AccessToken`；`Signature = md5Signature(...)`。
- 请求头：`baseHeaders` + `Sign-Type: 1`、`Signature`、`Timestamp`、`Accesstoken: <accessToken>`
  （**注意头名就是 `Accesstoken` 这个大小写**；HTTP 头大小写不敏感，但日志/对拍时别被误导）。
- 响应处理与 §4.1 相同。`redirect: follow`。

### 4.3 `requestJsonGet` —— 无签名 GET（215–230）

`baseHeaders` 直连（用于 `generateRsaKey` 网页链路），HTTP 非 2xx 抛 `<action> 请求失败 status=<s> body=...`；
响应必须是 JSON 对象，否则 `<action> 返回格式异常 body=...`。

### 4.4 `parseJsonSafe` / `firstString` / `shortText`

| Node | 行为 | Python 纯实现 |
| --- | --- | --- |
| `parseJsonSafe(text)` | `JSON.parse` 失败返回 `null` | `parse_json_safe`（失败 `None`） |
| `firstString(...)` | 首个 `String(v \|\| "")` 后 trim 的非空值 | `first_string` |
| `shortText(v, limit=320)` | `\|r`→`\\r`、`\n`→`\\n`，超长截断加 `...` | `short_text` |
| `appendQuery` | 跳过 `undefined/null/""`，`searchParams.set` 覆盖语义 | `append_query` |

---

## 5. 上传协议（`upload` action）

### 5.1 端到端时序

```text
runUpload(payload)
 ├─ 校验 cookie / access_token / session_key / 本地文件存在
 ├─ ensureFolderPath(["freedeckCYCloudSaves", ...remote_folder_parts])
 │    └─ 每级：listFolders(分页) → 找不到则 5 个建目录候选全试 → 重新 listFolders → 必须按名字精确命中
 ├─ getRsaKey()  // 网页 generateRsaKey（无签名） → api 签名 generateRsaKey 兜底
 ├─ uploadFileSlices()
 │    ├─ chunkSize = max(1 MiB, sliceSize)；chunkCount = max(1, ceil(fileSize/chunkSize))
 │    ├─ initMultiUpload            → uploadFileId
 │    ├─ for i in 1..chunkCount:
 │    │    ├─ getMultiUploadUrls(partInfo="<i>-<md5_b64>", uploadFileId) → uploadUrls.partNumber_i
 │    │    └─ PUT <requestURL>  body=分片字节  headers=解析后的 requestHeader
 │    └─ commitMultiUploadFile(uploadFileId, fileMd5, sliceMd5, lazyCheck=1, opertype=3) → userFileId
 └─ 返回 {folder_id, cloud_path, remote_name, user_file_id, file_size, chunk_count, ensure_trace}
```

### 5.2 目录确保（`ensureFolderPath` / `findFolderPath`）

- `normalizeFolderName(value)`：`trim()` 后把 `[\\/]+` 全部替换为 `_`；空串跳过。
- `listFolders` / `listFiles` 端点相同：`GET /api/open/file/listFiles.action`（openapi 签名，§4.1），
  query：`pageSize=60&pageNum=<n>&mediaType=0&folderId=<parent>&iconOption=5&orderBy=lastOpTime&descending=true`。
  响应字段：`fileListAO.folderList[]`（目录）/`fileListAO.fileList[]`（文件）/`fileListAO.count`。
- 分页：每页 60；`pageCount = max(1, ceil(count/60))`；列表为空或 `count<=0` 或到末页即停；目录最多 20 页、文件最多 30 页。
- 目录项映射：`id|folderId|fileId`（首个非空）→ id，`name|folderName|fileName` → name；
  文件项映射：`file_id = id|fileId|fileID`、`name = name|fileName`、`size = floor(Number(size||fileSize||0))` 且 `max(0,·)`、
  `last_op_time = lastOpTime|lastUpdateTime|modifyDate|createDate`。
- 建目录候选（5 个**全部**尝试并记录 `{ok,endpoint,method[,error]}`，不提前中断）：

| # | 端点 | 方法 | 表单 |
| --- | --- | --- | --- |
| 1 | `/api/open/file/createFolder.action` | POST | `folderName=<name>&parentFolderId=<parent>` |
| 2 | 同上 | POST | `name=<name>&parentFolderId=<parent>` |
| 3 | 同上 | POST | `folderName=<name>&folderId=<parent>` |
| 4 | `/api/open/batch/createBatchTask.action` | POST | `type=CREATE_FOLDER&targetFolderId=<parent>&taskInfos=[{"fileName":"<name>","isFolder":1}]` |
| 5 | 同上 | POST | `type=MKDIR&targetFolderId=<parent>&taskInfos=<同上>` |

- 创建后**重新** `listFolders` 并按 `name` 精确 `===` 匹配；仍找不到 → 抛 `无法创建或定位目录: <name>`。
- `trace` 元素：`{step:"ensure_folder", parent_folder_id, folder_name, created:bool, attempts:[...]}`（命中已有目录时 `created:false, found:true`）。
- `findFolderPath`（列版本用）：只查不建；缺失即返回 `{ok:false, folder_id:"", trace, reason:"folder_not_found", missing_name:"<name>"}`。

### 5.3 RSA 公钥获取（`getRsaKey`）

| 顺序 | 请求 | 说明 |
| --- | --- | --- |
| 1 | `GET https://cloud.189.cn/api/security/generateRsaKey.action?noCache=<ms>` | `requestJsonGet`（无签名，仅 base headers） |
| 2 | `GET https://api.cloud.189.cn/security/generateRsaKey.action` | `requestApiSigned`（query 为空 → 签名参数只有 `Timestamp`+`AccessToken`） |

响应字段：`pubKey`（`payload.pubKey` 或 `payload.data.pubKey`）、`pkId`（同结构），二者都非空才成功；
两条链路都失败抛 `RSA 公钥响应缺少 pubKey/pkId attempts=<attempts JSON>`。

### 5.4 上传域请求封装 `uploadRequest(uri, form)` —— 核心加密步骤

给定 `sessionKey`、RSA `{pubKey, pkId}` 与 `form`（**保持插入顺序**）：

1. `requestDate = String(Date.now())`；`requestId = randomUUID()`（带横线）。
2. `encryptSeed = uuidNoDash().slice(0, 16 + floor(random*16))`（16–31 位 hex）；`aesKey = encryptSeed.slice(0,16)`。
3. `formText = Object.entries(form).map(([k,v]) => `${k}=${v}`).join("&")` —— **值不做 URL 编码**（文件名在调用侧已 `encodeURIComponent`）。
4. `encryptedParamsHex = AES-128-ECB-PKCS7(formText, aesKey)` 小写 hex（空表单 → 加密 `""`，仍会填充）。
5. `signText = "SessionKey=<sessionKey>&Operate=GET&RequestURI=<uri>&Date=<requestDate>&params=<encryptedParamsHex>"`；
   `Signature = HMAC-SHA1(key=encryptSeed, msg=signText)` 小写 hex。
6. `EncryptionText = RSA-PKCS1v1.5(encryptSeed, pubKey)` 的 base64；`PkId = pkId`。
7. 请求：`GET https://upload.cloud.189.cn<uri>?params=<encryptedParamsHex>`（hex 直接拼，不再编码），
   头：`SessionKey`、`Signature`、`X-Request-Date`、`X-Request-ID`、`EncryptionText`、`PkId` + §4.1 的 base headers。
8. 响应：HTTP 2xx 且 JSON；**业务成功要求 `String(payload.code).trim() === "SUCCESS"`**（严格等于，其他一律失败）：
   - HTTP 非 2xx → `上传接口失败 status=<s> uri=<u> body=<...>`
   - 非 JSON → `上传接口返回非 JSON uri=<u> body=<...>`
   - 业务失败 → `上传接口业务失败 uri=<u> msg=<msg|message|JSON>`

> `accessToken` 只是 Python/JS 函数签名的一部分，上传域请求**不携带** AccessToken 头。

### 5.5 `initMultiUpload`

URI `/person/initMultiUpload`，表单（插入顺序）：

```text
parentFolderId=<目标目录ID>          # 缺省 "-11"
fileName=<encodeURIComponent(remoteName)>
fileSize=<文件字节数>
sliceSize=<chunkSize>                # 注意是 max(1 MiB, sliceSize) 之后的值
lazyCheck=1
```

响应取 `data.uploadFileId` 或根级 `uploadFileId`；缺失抛 `初始化上传缺少 uploadFileId`。

### 5.6 分片 URL 与 PUT

- 分片：`chunkSize = max(1024*1024, sliceSize || 10 MiB)`；`chunkCount = max(1, ceil(fileSize/chunkSize))`。
  0 字节文件同样有 1 个空分片（MD5 `d41d8cd98f00b204e9800998ecf8427e`，base64 `1B2M2Y8AsgTpgAmY7PhCfg==`）。
- 逐片读取（第 `i` 片 offset `(i-1)*chunkSize`，长度 `min(chunkSize, fileSize-offset)`）。
  每片计算：`md5 = MD5(chunk)`；`md5Base64 = base64(md5)`（标准 base64）；`md5HexUpper = hex(md5).upper()`；同时累计整文件 MD5。
- 请求 `GET /person/getMultiUploadUrls`，表单（插入顺序）：

```text
partInfo=<i>-<md5Base64>            # 例：1-ttgbNgpWctgMJ0MPORU+LA==
uploadFileId=<上一步 uploadFileId>
```

- 响应：根级 `uploadUrls["partNumber_<i>"] = {requestURL, requestHeader}`；`requestURL` 缺失 →
  `上传分片 URL 缺失 part=<i>`。
- `requestHeader` 是 URL 编码的 `k=v&k=v…` 串：Node `decodeURIComponent` 整串后按 `&` 拆、每项按**第一个** `=` 拆，
  key 为空（`idx<=0`）的项跳过；值内的 `=` 保留。
- `PUT <requestURL>`，body = 该分片原始字节，headers = 解析结果（**不带 Cookie/UA**）；HTTP 必须 2xx，
  否则 `分片上传失败 part=<i> status=<s> body=<...>`。

> aiohttp 实现注意：不要把 `requestHeader` 里的 `Content-Length`/`Host` 原样再塞给 aiohttp（会与自动生成值冲突/
> 触发 forbidden header）；只透传签名相关头即可，body 长度由 aiohttp 计算。OSS 签名只覆盖其列出的头。

### 5.7 `commitMultiUploadFile`

- `fileMd5 = MD5(全文件)` 小写 hex（流式累计）。
- `sliceMd5`：
  - `fileSize <= chunkSize` → 等于 `fileMd5`；
  - 否则 → `MD5( "\n".join(各分片 MD5 的大写 hex) )`（小写 hex 输出）。
- 请求 URI `/person/commitMultiUploadFile`，表单（插入顺序）：

```text
uploadFileId=<uploadFileId>
fileMd5=<小写 hex>
sliceMd5=<见上>
lazyCheck=1
opertype=3
```

- 响应取 `file.userFileId` → `data.userFileId` → 根级 `userFileId` 首个非空；全缺时 `user_file_id=""`（**不抛错**）。

### 5.8 返回结构（与 Node `runUpload` 字段逐一对齐）

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `folder_id` | str | 目标目录（叶级）ID |
| `cloud_path` | str | `/freedeckCYCloudSaves/<parts joined>/<remoteName>`（无 parts 时 `/freedeckCYCloudSaves/<name>`） |
| `remote_name` | str | 远端文件名（缺省=本地 basename） |
| `user_file_id` | str | commit 返回；可能为空串 |
| `file_size` | int | 字节数 |
| `chunk_count` | int | 分片数 |
| `ensure_trace` | list | §5.2 的 trace |

### 5.9 上传参考向量

见附录 B.3（AES）、B.2（HMAC）、B.5（sliceMd5 双分片）。

---

## 6. 列版本协议（`list_versions` action）

1. 入参：`cookie`、`session_key` 必填；`remote_folder_parts` 规整（去空、`[\\/]`→`_`）；`access_token` 传入但**不使用**。
2. `findFolderPath(["freedeckCYCloudSaves", ...parts])`：逐级 `listFolders` + 精确名字匹配；缺失直接回：

```json
{"exists": false, "folder_id": "", "files": [], "trace": [...], "reason": "folder_not_found"}
```

3. 找到叶目录后 `listFiles`（分页上限 30），过滤 `name.toLowerCase().endsWith(".7z")`。
4. 返回：

```json
{"exists": true, "folder_id": "<id>", "files": [
  {"file_id": "...", "name": "...7z", "size": 123, "last_op_time": "..."}
], "trace": [...]}
```

错误语义：缺少 `cookie`/`session_key` 抛 `缺少 cookie` / `缺少 session_key`；openapi 非 2xx/非 JSON 按 §4.1 抛错。
纯 Python 模块中 `run_list_versions` 严格校验 `session_key`（与 Node 对齐）；集成层便捷函数 `list_archives`
允许空 `session_key`（宽松，便于上层按需传入），二者都在文档/测试里显式标注。

---

## 7. 下载协议（`download_file` action）

### 7.1 获取直链（4 级回退，`getCloudFileDownloadUrl`）

| # | 请求 | 签名方式 |
| --- | --- | --- |
| 1 | `GET /api/open/file/getFileDownloadUrl.action?fileId=<id>&dt=1` @ `WEB_URL`（+`sessionKey`） | openapi 签名 |
| 2 | 同上但**无** `dt` | openapi 签名 |
| 3 | `GET /open/file/getFileDownloadUrl.action?fileId=<id>&dt=1` @ `API_URL` | api 签名（`AccessToken`） |
| 4 | 同上但**无** `dt` | api 签名 |

每级都先 `ensureSuccessPayload`，再从 `fileDownloadUrl|downloadUrl|url`（根级或 `data.*`）提取直链；
全部失败抛 `获取文件下载地址失败 attempts=<attempts JSON>`（attempts 为 `{ok:false, reason:"missing_url"|错误文本}`）。

### 7.2 直链下载与落盘（`downloadUrlToFile`）

- `target = path.resolve(localFilePath)`；`mkdir -p dirname(target)`。
- `GET <直链>`，头 = base headers（UA/Accept/Referer/Cookie），跟随重定向。
- HTTP 非 2xx 或无 body → `下载失败 status=<s> body=<...>`。
- 流式写文件（Node `pipeline(resp.body, createWriteStream)`；Python 64 KiB chunk 迭代）；完成后 `stat` 取大小。
- 返回 `{local_file_path, file_size}`；`runDownloadFile` 汇总 `{file_id, download_url, local_file_path, file_size}`。

### 7.3 入参校验顺序（与 Node 对齐）

`cookie` → `access_token` → `session_key` → `file_id` → `local_file_path`，分别抛
`缺少 cookie` / `缺少 access_token` / `缺少 session_key` / `缺少 file_id` / `缺少 local_file_path`。

> 与“安装下载”区分：`tianyi_client.fetch_download_url`（分享文件直链，现有纯 Python）用的是
> `shareId+fileId+dt=1` 的 api 签名，与本节云盘 `fileId+dt=1` 链路**不是同一个公式**，不要在纯 Python 云下载里复用。

---

## 8. 分享解析 Node 兜底协议（`tianyi_share_resolver.js`）

### 8.1 输入校验（顺序即 Node 的判断顺序）

| 校验 | 失败产物 |
| --- | --- |
| `share_url` 为空 | `{"ok":false,"error":"share_url_empty"}` |
| `cookie` 为空 | `{"ok":false,"error":"cookie_empty"}` |
| `new URL(share_url)` 失败 | `share_url_invalid` |
| host 不在 `cloud.189.cn` / `www.cloud.189.cn` | `share_host_invalid` |
| path 分段 `<2` 或 `parts[0] !== "t"` | `share_path_invalid` |

> Node 只支持 `/t/<code>`；Python 主链路 `parse_share_url` 额外支持 `/web/share?code=`（扩展，见 §8.7）。
> `pwd` 从 query `pwd` 取，可为空（无提取码分享）。

### 8.2 请求与响应体识别（`requestText`）

- `GET`，`redirect: follow`；请求头 = `User-Agent`（**Chrome/126.0.0.0**）、`Accept: application/json;charset=UTF-8`、`Cookie`；
  `listShareDir` 额外 `Sign-Type: 1`；**没有 Referer**。
- 返回 `{status, url(最终地址), text, bodyType, payload}`；`bodyType ∈ {empty,json,jsonp,html,xml,text}`
  （`{`/`[` 开头=json；`^\s*[\w.$]+\(([\s\S]+)\)\s*;?\s*$`=jsonp；`<` 开头按 `<!doctype html`/`<html` 区分 html/xml）。
- `payload = JSON.parse(text)` 失败再尝试 JSONP 解包，仍失败为 `null`。

### 8.3 兜底链路

| 步骤 | 请求 | 提取 |
| --- | --- | --- |
| 1（仅 `pwd` 非空） | `GET https://cloud.189.cn/api/open/share/checkAccessCode.action?noCache=<ms>&shareCode=<code>&accessCode=<pwd>` | 深度搜索 `shareId/shareID/shareid` |
| 2（必做） | `GET .../api/open/share/getShareInfoByCodeV2.action?noCache=<ms>&shareCode=<code>` | 深度搜索 shareId；`fileId/fileID/fileid`→rootFileId；`isFolder`→isFolder |
| 3（仍缺 shareId） | 无 | 正则从 info 响应文本、最终 URL 提取（3 条模式：`"shareId":"..."`、`shareId[:=]...`、`?shareId=`） |
| 4 | `GET .../api/open/share/listShareDir.action` | 见下 |

第 2 步后 `rootFileId` 缺省回填为 `shareId`；4 步后仍无 `shareId` → 返回
`{"ok":false,"error":"js_share_parse_failed_no_shareid","diagnostics":{share_code,share_url,attempts,check_payload_keys,info_payload_keys}}`。

`listShareDir` 的 query 取决于 `isFolder`：

```text
isFolder=true:
  noCache=<ms>&pageNum=1&pageSize=60&fileId=<shareId>&shareDirFileId=<shareId>
  &isFolder=true&shareId=<shareId>&shareMode=1&iconOption=5
  &orderBy=lastOpTime&descending=true&accessCode=<pwd>
isFolder=false:
  noCache=<ms>&fileId=<rootFileId||shareId>&shareMode=1&isFolder=false
  &shareId=<shareId>&iconOption=5&pageNum=1&pageSize=10&accessCode=<pwd>
```

### 8.4 深度提取语义（必须逐点复刻，否则字段抽取顺序可能不同）

- `getDeepString(payload, keys)` / `getDeepArray(payload, keys)`：栈式深度遍历；
  数组先展开元素；对象按 `Object.entries` 插入顺序**边遍历边判 key**（命中立即返回）；对象用 visited 去重。
- key 比较：`String(rawKey).toLowerCase()`；值：`String(rawValue || "").trim()`（**假值 0/false/"" 都变空**）。
- `getDeepArray` 只认数组值，返回第一个命中数组。
- `mapFilesFromPayload`：`getDeepArray(["fileList","files","rows","list"])` → 行映射
  `file_id = id||fileId`（必填，空则丢行）、`name = name||fileName||"file-<id>"`、
  `size = max(0, parseInt(size ?? fileSize))`、`is_folder = toFolderFlag(isFolder)`（`"1"/"true"`，忽略大小写/空白）。
- 若 `files` 为空且 `rootFileId` 存在：兜底单文件
  `{file_id: rootFileId, name: info.name||fileName||"single-file", size: parseInt(info.size||fileSize), is_folder: false}`。
- `attempts` 元素：`{ok,status,endpoint,step,[message],[share_id],[body_type],[body_preview]}`；
  步骤名：`check_access_code_primary_js`、`get_share_info_js`、`list_share_dir_js`；`body_preview=shortText(text,320)`。

### 8.5 返回结构

```json
{"ok": true,
 "data": {"share_code": "...", "share_id": "...", "pwd": "...",
          "files": [{"file_id":"...","name":"...","size":0,"is_folder":false}]},
 "diagnostics": {"attempts": [...]}}
```

### 8.6 纯 Python 对应实现（`py_modules/tianyi_share_resolver.py`）

- `resolve_share(share_url, cookie, *, timeout=28.0, session=None) -> dict`：JS 链路 + Python 扩展（`/web/share`
  链接、根级 `is_folder`、`direct_url` 行内直链、`diagnostics.share_id_source`）。
- `resolve_share_result(...) -> dict`：**JS 兼容信封**（成功 `{ok,data{share_code,share_id,pwd,files[{file_id,name,size,is_folder}]},diagnostics{attempts}}`；
  失败 `{ok:false,error:<稳定 code>,message,diagnostics}`），可直接喂给现有 `_build_resolved_share_from_payload`。
- 稳定错误码：`share_url_empty` / `cookie_empty` / `share_url_invalid` / `share_host_invalid` / `share_path_invalid` /
  `share_parse_failed_no_share_id` / `network_error` / `timeout` / `tls_error` / `share_resolve_failed` / `share_resolver_exception`。
- 步骤名加 `_py` 后缀以区分：`check_access_code_primary_py`、`get_share_info_py`、`list_share_dir_py`。

### 8.7 Node 版与现有 Python `resolve_share` 的已知差异（切换前必读）

| 维度 | Node 兜底 `tianyi_share_resolver.js` | 现有 Python 主链路 `tianyi_client.resolve_share` | 纯 Python 兜底 `tianyi_share_resolver.py` |
| --- | --- | --- | --- |
| 链接形态 | 仅 `/t/<code>` | `/t/<code>` + `/web/share?code=` | 两种都支持（扩展） |
| 请求画像 | 单一 GET（cloud host） | 多画像（GET/POST、cloud/api host）+ Referer | 单一 GET（对齐 Node） |
| UA | Chrome/126.0.0.0 | Chrome/126.0.6478.183 | Chrome/126.0.0.0（对齐 Node） |
| Referer | 无 | `https://cloud.189.cn/t/<code>[?pwd=]` | 无（对齐 Node） |
| `listShareDir` | 单次 | 多画像重试 + root 重试 | 单次（对齐 Node） |
| HTML 落地页兜底 | 无 | 有（从分享页 HTML 提 shareId） | 无（对齐 Node；主链路已有） |
| 失败错误码 | `js_share_parse_failed_no_shareid` | 中文错误 + diagnostics | `share_parse_failed_no_share_id`（映射见下表） |
| 输出形态 | `{ok,data,diagnostics}` | `ResolvedShare` dataclass | `resolve_share`→dict；`resolve_share_result`→JS 信封 |

JS → Python 纯实现的错误码映射（集成层做兼容翻译时用）：

| JS error | Python `ShareResolveError.code` |
| --- | --- |
| `share_url_empty` | `share_url_empty` |
| `cookie_empty` | `cookie_empty` |
| `share_url_invalid` | `share_url_invalid` |
| `share_host_invalid` | `share_host_invalid` |
| `share_path_invalid` | `share_path_invalid` |
| `js_share_parse_failed_no_shareid` | `share_parse_failed_no_share_id` |
| `stdin_json_invalid` / `node_fetch_unavailable` | 不适用（无子进程） |
| `js_resolver_exception` | `share_resolver_exception` |

---

## 9. 错误语义汇总

### 9.1 云上传 / 列版本 / 下载

| 场景 | Node 抛出的 message | Python 纯实现（`CloudUploadError`） |
| --- | --- | --- |
| 缺登录/参数 | `缺少 cookie` / `缺少 access_token` / `缺少 session_key` / `缺少 file_id` / `缺少 local_file_path` / `待上传文件不存在` | 同文案 |
| HTTP 非 2xx | `请求失败 status=<s> endpoint=<e> body=<…>`；`上传接口失败 status=<s> uri=<u> body=…`；`下载失败 status=<s> body=…`；`<action> 请求失败 status=…` | 同文案 |
| 响应非 JSON | `响应非 JSON endpoint=<e> body=…` / `上传接口返回非 JSON uri=<u> body=…` | 同文案 |
| 业务码失败 | `<action> 失败 code=<c>[ msg=<m>]`（openapi/api）；`上传接口业务失败 uri=<u> msg=<m>`（上传域 code≠SUCCESS） | 同文案 |
| 目录 | `无法创建或定位目录: <name>` | 同文案 |
| RSA | `RSA 公钥响应缺少 pubKey/pkId attempts=<json>` | 同文案（`pub_key`/`pk_id` 内部命名） |
| 上传 | `待上传文件无效` / `初始化上传缺少 uploadFileId` / `上传分片 URL 缺失 part=<i>` / `分片上传失败 part=<i> status=<s> body=…` | 同文案 |
| 下载 | `本地下载路径无效` / `获取文件下载地址失败 attempts=<json>` | 同文案 |
| 未知 action | `不支持的 action: <action>` | 同文案 |
| 顶层失败信封 | `{ok:false,error:<短文本>,diagnostics:{error_type:"Error",message:<短文本>}}`，exit 1 | `run_action` 返回同结构，`error_type=CloudUploadError`（类名差异，见 §10.3 注） |

### 9.2 子进程 / 运行时（Python 侧）

| 场景 | `TianyiApiError` 文案 |
| --- | --- |
| 找不到 node | `未找到 node 运行时：请先执行 'make runtime'…FREEDECKCY_NODE_BIN…` |
| 脚本缺失 | `JS 云上传脚本不存在` / `JS 解析器不存在` |
| 启动失败 | `node 运行时不可用，无法执行云上传: <bin>` / `启动云上传脚本失败: <exc>` |
| 超时 | `云上传执行超时` / `JS 解析器执行超时` |
| 进程失败 | `云上传脚本执行失败: script=<p> err=<stderr 或 code=<n>>` |
| 无输出 / 非 JSON / 结构异常 | `云上传脚本无输出…` / `云上传脚本输出非 JSON…` / `云上传脚本输出结构异常` / `云上传脚本缺少 data` |
| Node 业务失败 | 透传 `error` 文本，`diagnostics` 透传 |

### 9.3 不可重试语义（编排注意）

- 上传是**多步有副作用**流程：`initMultiUpload` 之后失败会遗留未 commit 的 uploadFileId（服务端会过期），
  重试从 `ensureFolderPath` 重新开始是安全的；**不要**在 Python 失败后自动回退 Node 重跑同一文件——会产生重复文件。
  建议回退只用于“实现不可用”（模块导入失败/脚本缺失），见 §10.6 与 §13 第 15 条。

---

## 10. 纯 Python 目标架构（模块边界）

### 10.1 依赖图与约束

```text
tianyi_client.py（集成层，后续 wave；公开 API 签名不变）
 ├── cloud_crypto.py            # 纯 stdlib，无 I/O，无 aiohttp
 ├── tianyi_cloud_upload.py     # aiohttp + cloud_crypto；不 import tianyi_client
 ├── tianyi_share_resolver.py   # aiohttp；不 import tianyi_client（TLS 上下文为延迟导入，失败降级）
 └── （Node 回退）py_modules/node_fallback/tianyi_cloud_upload.{js,cjs} / tianyi_share_resolver.js
```

约束：
- **不新增第三方依赖**；`.pydeps` 里只有 aiohttp 及其依赖，没有 `cryptography`/`pycryptodome`（已实测），故 crypto 必须纯 stdlib。
- 三个新模块之间单向依赖：`tianyi_cloud_upload` → `cloud_crypto`；`tianyi_share_resolver` 独立。
- 新模块**不得**在 import 期 import `tianyi_client`（会与集成层循环）；TLS 上下文用函数内延迟导入
  （`_create_session`/`build_tls_context`），失败退回 aiohttp 默认校验或内置 `cacert.pem`。
- 所有底层函数第一个参数是「类 `aiohttp.ClientSession`」鸭子对象；编排函数额外接受 `session=` 关键字，
  便于离线测试注入 FakeSession，**不联网**。
- 本地文件路径解析用 `Path(...).resolve()`（等价 `path.resolve`）；错误文案尽量与 Node 逐字一致。

### 10.2 `py_modules/cloud_crypto.py`（公开 API）

| 函数 | 对应 Node | 说明 |
| --- | --- | --- |
| `md5_hex(text) -> str` | `md5Hex` | str 按 UTF-8 / bytes 原样；小写 hex |
| `md5_signature(params) -> str` | `md5Signature` | None 过滤、localeCompare 排序、`k=v&…`；`_js_value_text` 处理 bool→`true/false` |
| `hmac_sha1_hex(text, key) -> str` | `hmacSha1Hex` | 参数顺序 (text, key) |
| `aes_128_ecb_encrypt_hex(data, key) -> str` | `aesEncryptHex` | key 必须 16 字节；PKCS#7 总填充；小写 hex |
| `rsa_encrypt_base64(text, pub_key_b64) -> str` | `rsaEncryptBase64` | 接受 SPKI base64 / PEM / PKCS#1；随机 PS；长度=模数字节数 |
| `uuid_no_dash() -> str` | `uuidNoDash` | 32 位小写 hex |

异常：`ValueError`（key 长度/公钥解析/明文过长）、`TypeError`（类型非法）；不抛自定义异常。
边界：`md5_signature(None)` 返回空串的 MD5；非 Mapping 抛 `TypeError`。

### 10.3 `py_modules/tianyi_cloud_upload.py`（公开 API）

**错误类型**：`CloudUploadError(RuntimeError)`，带 `.diagnostics`（与 `TianyiApiError` 同构，便于上层统一捕获）。

**action 级（与 Node CLI 一一对应，推荐集成入口）**：

| 函数 | 对应 Node | 返回 |
| --- | --- | --- |
| `run_action(payload, *, session=None, timeout_seconds=None)` | 整个 CLI（stdin/stdout 契约） | `{ok,data}` / `{ok:false,error,diagnostics}`；未知 action 同 Node 文案 |
| `run_upload(payload, *, session=None, timeout_seconds=360, slice_size=10MiB)` | `runUpload` | §5.8 的 dict |
| `run_list_versions(payload, *, session=None, timeout_seconds=180)` | `runListVersions` | §6 的 dict |
| `run_download_file(payload, *, session=None, timeout_seconds=600)` | `runDownloadFile` | `{file_id,download_url,local_file_path,file_size}` |

**集成便捷入口**（签名对齐 `tianyi_client` 现有公开函数，供后续 wave 直接调用）：

| 函数 | 返回 |
| --- | --- |
| `upload_archive(cookie, access_token, session_key, local_path, remote_folder, remote_name=None, *, timeout=360, session=None, slice_size=10MiB)` | 同 `run_upload` |
| `list_archives(cookie, access_token, remote_folder, session_key="", *, timeout=180, session=None)` | `.7z` 文件列表（目录不存在=空列表）；`access_token` 仅为签名对齐保留 |
| `download_archive(cookie, access_token, file_id, local_path, session_key="", *, timeout=600, session=None)` | 同 `run_download_file` |

**分步函数（对照 Node 函数名，便于单测与排障）**：`request_open_api`、`request_api_signed`、`request_json_get`、
`list_folders`、`list_files`、`create_folder_candidates`、`ensure_folder_path`、`find_folder_path`、`get_rsa_key`、
`upload_request`、`parse_request_header_pairs`、`upload_file_slices`、`extract_download_url`、
`get_cloud_file_download_url`、`download_url_to_file`；辅助：`now_ms`、`short_text`、`append_query`、`parse_json_safe`、
`first_string`、`normalize_folder_name`、`base_headers`、`ensure_success_payload`。
常量：`WEB_URL`/`API_URL`/`UPLOAD_URL`/`APP_KEY`/`ROOT_FOLDER_ID`/`DEFAULT_SLICE_SIZE`/`MIN_SLICE_SIZE`/
`USER_AGENT`/`CLOUD_SAVE_ROOT_FOLDER`/`MAX_FOLDER_PAGES`/`MAX_FILE_PAGES`/`PAGE_SIZE`/超时常量。

> `run_action` 与 Node 信封的**已知差异**：失败时 `diagnostics.error_type` 是 Python 异常类名
> （如 `CloudUploadError`），Node 是 `Error`；其余字段（`error` 文本、`ok`、`diagnostics.message`）一致。

### 10.4 `py_modules/tianyi_share_resolver.py`（公开 API）

| 名称 | 说明 |
| --- | --- |
| `ShareResolveError(message, *, code="share_resolve_failed", diagnostics=None)` | 带稳定 `.code` 与 `.diagnostics` |
| `ShareLink(share_url, host, share_code, pwd="")` | `parse_share_url` 结果 |
| `parse_share_url(share_url) -> ShareLink` | `/t/<code>`、`/web/share?code=`；错误码见 §8.6 |
| `detect_body_type(text) -> str` | 对齐 Node `detectBodyType` |
| `parse_json_like(text) -> object` | JSON/JSONP，失败 None |
| `get_deep_string(payload, keys) -> str` / `get_deep_array(payload, keys) -> list` | 对齐 Node 深度遍历 |
| `extract_share_id_from_text(text) -> str` | 3 条正则，对齐 Node |
| `build_headers(cookie, extra_headers=None) -> dict` | UA/Accept/Cookie + 覆盖项 |
| `request_text(url, cookie, extra_headers=None, *, session=None, timeout=28.0) -> dict` | `{status,url,text,body_type,payload}`；TLS/超时/网络分别抛 `tls_error`/`timeout`/`network_error` |
| `map_files_from_payload(payload) -> list` | 行规范化；**返回键是 `file_name`**（JS 信封层再映射成 `name`），并扩展 `direct_url` |
| `resolve_share(share_url, cookie, *, timeout=28.0, session=None) -> dict` | 完整兜底链；失败抛 `ShareResolveError` |
| `resolve_share_result(share_url, cookie, *, ...) -> dict` | JS 兼容信封（§8.6） |
| `build_tls_context() -> ssl.SSLContext` | 优先复用 `tianyi_client.build_tls_context`（延迟导入），失败回退内置 `cacert.pem`/系统 CA |

### 10.5 集成层 `py_modules/tianyi_client.py`（后续 wave，不在本波改动）

保持公开 API 与返回结构完全不变；仅在内部增加分派：

```python
# 建议实现（伪代码，供后续 wave 落地）
async def upload_archive_to_cloud(...):
    impl = _resolve_cloud_impl()          # FREEDECKCY_CLOUD_IMPL: auto|python|node（默认 auto）
    if impl != "node":
        try:
            return await tianyi_cloud_upload.upload_archive(...)   # 内部会 fetch 的 access_token/session_key 由本层照旧传入
        except _PythonImplUnavailable:
            if impl == "python":
                raise
    return await _upload_archive_via_js(...)                       # 现有 Node 路径原样保留
```

要点：
- `fetch_access_token` / `fetch_session_key` 已由 `tianyi_client` 纯 Python 实现（`ssoH5` + `getUserBriefInfo` 主链路、
  `getSessionForPC` 兜底），**新旧两条路径共用**，无需改。
- `resolve_share` 的 Node 兜底调用点有两处（`shareId` 缺失、`listShareDir` 失败，`tianyi_client.py` 1374–1417/1504–1594），
  切换时把 `_resolve_share_via_js` 换成 `tianyi_share_resolver.resolve_share_result` 即可；
  `_build_resolved_share_from_payload` 可直接消费其 `data`（字段已对齐）。
- 建议保留 `_invoke_cloud_helper_via_js` / `_resolve_share_via_js` 与 `py_modules/node_fallback/*.js` 文件，回退开关是发布回滚保险。

切换所依赖的**既有纯 Python 上游**（本轮不改、Node 协议也不涉及，列明便于完整性）：

| 端点 | 主机 | 作用 |
| --- | --- | --- |
| `GET /open/oauth2/ssoH5.action` | `api.cloud.189.cn` | `fetch_access_token`：手动跟随 302（最多 12 跳），从跳转 URL 的 `accessToken` 查询参数提取 |
| `GET /api/portal/v2/getUserBriefInfo.action?noCache=<ms>` | `cloud.189.cn` | `fetch_session_key` 主链路：直接取 `sessionKey` |
| `GET/POST /getSessionForPC.action?appId=&clientType=TELEPC&version=6.2&channelId=web_cloud.189.cn&rand=<ms>&accessToken=<token>` | `api.cloud.189.cn` | `fetch_session_key` 兜底：appId `600100422`/`8025431004` 两画像 × GET/POST 依次尝试 |

> 这两类端点/函数都已有纯 Python 实现与测试（见 §11.3），纯 Python 云上传只需接收它们产出的
> `access_token` / `session_key`，不需要重新实现登录链。

### 10.6 开关与回退矩阵（建议，定稿以 wave-2 PR 为准）

| 环境变量 | 取值 | 语义 |
| --- | --- | --- |
| `FREEDECKCY_CLOUD_IMPL` | `auto`（默认）/ `python` / `node` | 云上传/列版本/下载实现选择；`auto`=Python 优先，仅“实现不可用”时回退 Node |
| `FREEDECKCY_SHARE_IMPL` | `auto`（默认）/ `python` / `node` | 分享解析兜底实现选择；与云盘开关独立（分享只在兜底场景才触发） |
| `FREEDECKCY_NODE_BIN` | 路径 | 已有变量；`node` 模式/回退时定位 node |

| action | Python | Node `.js` | Node `.cjs`（仅当 `.js` 缺失） |
| --- | --- | --- | --- |
| upload | ✅ 默认 | ✅ `FREEDECKCY_CLOUD_IMPL=node` | ✅ 但仅 upload |
| list_versions | ✅ 默认 | ✅ | ❌ “不支持的 action” |
| download_file | ✅ 默认 | ✅ | ❌ “不支持的 action” |
| 分享兜底 | ✅ 默认 | ✅ `FREEDECKCY_SHARE_IMPL=node` | — |

`auto` 的回退判定建议只认「实现不可用」：模块 ImportError、`node` 脚本缺失/不可执行；**不要**在 HTTP/业务失败后
自动 Node 重跑（上传有副作用，见 §9.3），保持失败可见。

---

## 11. Node 函数 → Python 函数 → 测试 对照表

> “Node 函数（行）”列行号锚定基线 `783d73c` 的 `py_modules/node_fallback/*.js`；Python 列只写函数名（wave-1 文件仍在并行迭代，
> 行号会漂移）。测试列：`tests/test_cloud_crypto.py`（62 例）、`tests/test_cloud_upload_py.py`（115 例）、
> `tests/test_share_resolver_py.py`（52 例）；写作时三文件合计 229 例、`223 passed / 6 skipped`
> （Node 对拍用例在 node 不在 PATH 时 skip）。
> `tests/sim/*` 是既有公共 API 流程测试（monkeypatch `tianyi_client` 的公开函数，不触 Node）。

### 11.1 云上传 / 列版本 / 下载（`py_modules/node_fallback/tianyi_cloud_upload.js`）

| Node 函数（行） | Node 现状（Python 织入） | 纯 Python 目标（`tianyi_cloud_upload.py` / `cloud_crypto.py`） | 测试 |
| --- | --- | --- | --- |
| `md5Hex` 31 | 无（`fetch_download_url` 内联 MD5，公式不同） | `cloud_crypto.md5_hex` | `tests/test_cloud_crypto.py::test_md5_hex_*` |
| `md5Signature` 35 | 无 | `cloud_crypto.md5_signature` | `tests/test_cloud_crypto.py::test_md5_signature_*`（JS 排序 + `matches_node`）；`tests/test_cloud_upload_py.py::test_signature_reference_matches_cloud_crypto_for_protocol_params` |
| `hmacSha1Hex` 42 | 无 | `cloud_crypto.hmac_sha1_hex` | `tests/test_cloud_crypto.py::test_hmac_sha1_*` |
| `aesEncryptHex` 46 | 无 | `cloud_crypto.aes_128_ecb_encrypt_hex` | `tests/test_cloud_crypto.py::test_aes_*`（FIPS-197 / SP800-38A / Node 对拍） |
| `rsaEncryptBase64` 53 | 无 | `cloud_crypto.rsa_encrypt_base64` | `tests/test_cloud_crypto.py::test_rsa_*`（双向 Node 对拍） |
| `uuidNoDash` 65 | 无 | `cloud_crypto.uuid_no_dash` | `tests/test_cloud_crypto.py::test_uuid_no_dash_*` |
| `appendQuery` 72 | `_build_profile_url`（分享用，语义不同） | `append_query` | `tests/test_cloud_upload_py.py::test_append_query_*` |
| `parseJsonSafe` 81 / `firstString` 89 / `shortText` 25 | `_normalize_json_payload` / `_get_json_value` / `_short_text`（语义有差异，不复用） | `parse_json_safe` / `first_string` / `short_text` | `tests/test_cloud_upload_py.py::test_parse_json_safe` / `test_first_string_skips_falsy_values` / `test_short_text_single_line_and_truncation` |
| `ensureSuccessPayload` 97 | `_is_success`/`_extract_api_error`（**不复用**：Node 成功码集合不同） | `ensure_success_payload` | `tests/test_cloud_upload_py.py::test_ensure_success_payload_*` |
| `baseHeaders` 118 | `_headers`（Accept/Referer 不同） | `base_headers` | `tests/test_cloud_upload_py.py::test_base_headers_*` |
| `requestOpenApi` 127 | 无 | `request_open_api` | `tests/test_cloud_upload_py.py::test_request_open_api_*`（FakeSession + 固定签名断言） |
| `requestApiSigned` 178 | 无 | `request_api_signed` | `tests/test_cloud_upload_py.py::test_request_api_signed_*` |
| `requestJsonGet` 215 | `_json_get`（允许 XML 兜底/不同头，不复用） | `request_json_get` | `tests/test_cloud_upload_py.py::test_request_json_get_*` |
| `listFolders` 232 | 无 | `list_folders` | `tests/test_cloud_upload_py.py::test_list_folders_*`（分页/字段回退） |
| `listFiles` 272 | 无 | `list_files` | `tests/test_cloud_upload_py.py::test_list_files_*` |
| `normalizeFolderName` 318 | 无 | `normalize_folder_name` | `tests/test_cloud_upload_py.py::test_normalize_folder_name_*` |
| `createFolderCandidates` 323 | 无 | `create_folder_candidates` | `tests/test_cloud_upload_py.py::test_create_folder_candidates_*`（5 候选全试 + 失败继续） |
| `ensureFolderPath` 381 | 无 | `ensure_folder_path` | `tests/test_cloud_upload_py.py::test_ensure_folder_path_*`（trace/创建后刷新/失败文案） |
| `findFolderPath` 421 | 无 | `find_folder_path` | `tests/test_cloud_upload_py.py::test_find_folder_path_*`（`folder_not_found` 结构） |
| `getRsaKey` 453 | 无 | `get_rsa_key` | `tests/test_cloud_upload_py.py::test_get_rsa_key_*`（两条链路回退） |
| `uploadRequest` 499 | 无 | `upload_request` | `tests/test_cloud_upload_py.py::test_upload_request_*`（AES/HMAC/RSA 头 + code=SUCCESS 校验） |
| `parseRequestHeaderPairs` 543 | 无 | `parse_request_header_pairs` | `tests/test_cloud_upload_py.py::test_parse_request_header_pairs_*`（编码/空 key/值内 `=`） |
| `uploadFileSlices` 557 | 无 | `upload_file_slices` | `tests/test_cloud_upload_py.py::test_upload_file_slices_*`（分片数/partInfo/sliceMd5/PUT 顺序） |
| `extractDownloadUrl` 678 | `_get_json_value`（候选键近似） | `extract_download_url` | `tests/test_cloud_upload_py.py::test_extract_download_url_*` |
| `getCloudFileDownloadUrl` 686 | 无 | `get_cloud_file_download_url` | `tests/test_cloud_upload_py.py::test_get_cloud_file_download_url_*`（4 级回退 attempts） |
| `downloadUrlToFile` 731 | 无（下载直链由 aria2 负责，另一链路） | `download_url_to_file` | `tests/test_cloud_upload_py.py::test_download_url_to_file_*`（流式落盘/父目录创建） |
| `runUpload` 757 | `_upload_archive_via_js` 2120 | `run_upload` / `upload_archive` / `run_action` | `tests/test_cloud_upload_py.py::test_run_upload_*` + `tests/sim/test_cloud_save_sim.py`（公共 API 流程，FakeCloud） |
| `runListVersions` 808 | `_invoke_cloud_helper_via_js`（`list_cloud_archives` 2185 内） | `run_list_versions` / `list_archives` | `tests/test_cloud_upload_py.py::test_run_list_versions_*` + `tests/sim/test_restore_sim.py` |
| `runDownloadFile` 845 | `_invoke_cloud_helper_via_js`（`download_cloud_archive` 2236 内） | `run_download_file` / `download_archive` | `tests/test_cloud_upload_py.py::test_run_download_file_*` + `tests/sim/test_cloud_save_sim.py`（恢复流程） |
| `readStdinJson` 876 / IIFE 892 | `_invoke_cloud_helper_via_js` 2022 | `run_action`（信封） | `tests/test_cloud_upload_py.py::test_run_action_*` |
| （`.cjs` 仅 upload） | 兜底文件选择 `_get_js_cloud_upload_path` 1811 | 无对应（Python 无此限制） | `tests/test_cloud_crypto.py` 的“模块无 Node/子进程依赖”断言 |

### 11.2 分享解析（`py_modules/node_fallback/tianyi_share_resolver.js` → `py_modules/tianyi_share_resolver.py`）

| Node 函数（行） | Python 目标（`tianyi_share_resolver.py`，按名引用；行号随并行迭代漂移） | 测试（`tests/test_share_resolver_py.py`） |
| --- | --- | --- |
| `shortText` 8 | `_short_text` | `test_resolve_share_*`（diagnostics 断言） |
| `detectBodyType` 14 | `detect_body_type` | `test_detect_body_type` |
| `parseJsonLike` 27 | `parse_json_like` | `test_parse_json_like_handles_json_and_jsonp` |
| `getDeepString` 48 | `get_deep_string` | `test_get_deep_string_and_array` |
| `getDeepArray` 80 | `get_deep_array` | 同上 |
| `asInt` 109 | `_as_int` | `test_map_files_from_payload_*` |
| `toFolderFlag` 115 | `_to_folder_flag` | 同上 |
| `extractShareIdFromText` 120 | `extract_share_id_from_text` | `test_extract_share_id_from_text` |
| `buildHeaders` 135 | `build_headers` | `test_request_text_*` |
| `requestText` 146 | `request_text` | `test_request_text_uses_injected_session_and_parses_payload` / `_maps_client_error_to_network_error` / `_maps_timeout` |
| `mapFilesFromPayload` 166 | `map_files_from_payload` | `test_map_files_from_payload_normalizes_rows` / `_empty_and_fallback_name` |
| `appendAttempt` 185 | `_append_attempt` | `test_resolve_share_failure_has_code_and_diagnostics` |
| `run` 199 | `resolve_share` / `resolve_share_result` | `test_resolve_share_happy_path_with_pwd`、`_pwd_missing_skips_check_access_code`、`_uses_check_share_id_when_info_payload_empty`、`_extracts_share_id_from_html_body`、`_extracts_share_id_from_final_redirect_url`、`_falls_back_to_single_file_with_direct_url`、`_handles_jsonp_info_payload`、`_list_request_profile`、`_failure_has_code_and_diagnostics`、`_network_error_propagates_with_attempts`、`_validates_inputs_before_network`、`_end_to_end_with_fake_aiohttp_session` |
| `readAllStdin` 366 / `main` 374 | `resolve_share_result`（JS 信封） | `test_resolve_share_result_success_matches_js_envelope` / `_failure_does_not_raise` |
| （无） | `parse_share_url` | `test_parse_share_url_*`（t 链接/web share/非法输入） |

### 11.3 现有 Python 织入点 / 公共 API 的测试面

| 现有函数（`tianyi_client.py`） | 相关测试 |
| --- | --- |
| `upload_archive_to_cloud` / `list_cloud_archives` / `download_cloud_archive` | `tests/sim/fakes.py::FakeCloud` + `tests/sim/test_cloud_save_sim.py`、`tests/sim/test_restore_sim.py`、`tests/sim/test_http_sim.py`（monkeypatch 公共 API，覆盖上传/恢复/HTTP 流程契约） |
| `_invoke_cloud_helper_via_js` | 无直接单测（依赖子进程）；wave-2 切换时建议补 FakeSession 级协议测试 |
| `resolve_share` | `tests/test_emulator.py`、`tests/test_install_pipeline.py`、`tests/sim/test_install_sim.py`（均 monkeypatch `resolve_share`，覆盖调用方契约）；纯解析逻辑目前无直接单测 |
| `probe_resume_support` | `tests/test_resume_probe.py`（Range 探测各分支） |
| `build_tls_context` | `tests/test_tls_bundle.py` |
| `parse_share_url` | `tests/test_catalog_platform.py`（导入/基本行为） |
| HTTP 云存档路由（`tianyi_http.py`） | `tests/test_http_handlers.py`（P1 契约覆盖，含 cloud-save 路由注册/参数校验） |

新增测试文件（wave-1，写作时三文件合计 229 例、`223 passed / 6 skipped`；Node 对拍用例在 node 不在 PATH 时 skip）：
- `tests/test_cloud_crypto.py`：62 例。AES FIPS-197 / SP800-38A、PKCS#7 规则、MD5 RFC1321、HMAC-SHA1 RFC2202、
  JS `localeCompare` 排序与真实参数签名、RSA 生成密钥/双向 Node 对拍/非法公钥、模块只依赖 stdlib 且不反向 import 编排模块。
- `tests/test_cloud_upload_py.py`：115 例。常量/工具函数、签名参考向量、`request_open_api` GET/POST 的 URL+签名+表单体、
  `request_api_signed` 头、目录分页/建目录/路径定位、RSA 双链路、`upload_request`（AES/HMAC/RSA/严格 code=SUCCESS）、
  分片（多片/单片/空文件/缺 URL/PUT 失败）、下载直链 4 级回退与流式落盘、`run_*` 编排与 `run_action` 信封、
  `upload_archive`/`list_archives`/`download_archive` 集成入口。
- `tests/test_share_resolver_py.py`：52 例（含参数化）。链接解析、bodyType/JSONP、深度提取、字段映射、兜底链各分支、
  清单请求画像、JS 信封、TLS/网络异常映射、FakeSession 端到端。

---

## 12. 验收与对比方法

### 12.1 离线单测（无网络）

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' `
  -m pytest tests/test_cloud_crypto.py tests/test_cloud_upload_py.py tests/test_share_resolver_py.py -q
```

写作时基线（wave-1 工作区实测）：三文件合计 229 例，**223 passed / 6 skipped**（skip 为 node 对拍用例，node 不在 PATH 时跳过）。
wave-1 并行任务仍可能调整用例；最终以合并后全量 `make test` 为准。

### 12.2 双实现对比（有 node 的机器）

1. 对同一份 payload（cookie/access_token/session_key/文件/目录）分别跑
   `FREEDECKCY_CLOUD_IMPL=python` 与 `=node`（该开关为 §10.6 的建议契约，wave-2 落地后可用；
   未落地前可直接分别调用 `tianyi_cloud_upload.run_action` 与 `py_modules/node_fallback/tianyi_cloud_upload.js`）；
2. 对比返回字段（§5.8/§6/§7.2）、服务端目录内容（文件名/大小/分片数）与 `ensure_trace`；
3. 上传对拍重点：`user_file_id` 非空、`chunk_count` 一致、云端文件能被官方客户端正常下载（`sliceMd5` 校验通过）；
4. 分享对拍：同一 `share_url` 的 `share_code/share_id/files[].file_id/size/is_folder` 一致（UA 不同不影响结果时以最终清单为准）。

### 12.3 无 node 冒烟

在 `PATH` 中移除 node 且不设置 `FREEDECKCY_NODE_BIN` 的环境（或 `RUNTIME_ONLY=aria2,7z` 打包的 zip）验证：
上传/列版本/下载/分享兜底全部可用；`python -c "import tianyi_cloud_upload, tianyi_share_resolver"` 无 Node 依赖。

---

## 13. 已知坑 / 实现注意事项

1. **签名排序**：`localeCompare` ≠ `sorted()`；见 §3.1，已用固定向量锁定。
2. **会话不签名**：`sessionKey` 拼 URL 但**不进** md5 签名；`AccessToken` 在 apiSigned 中**进**签名、并作为 `Accesstoken` 头。
3. **AES 明文不 URL 编码**：`formText` 直接 `k=v&…`；`fileName` 在进 form 前已 `encodeURIComponent`。
4. **上传域 code 必须严格 `"SUCCESS"`**；openapi 成功码允许空/`0`/`SUCCESS`/`success`（两套语义别混用）。
5. **`sliceMd5` 多分片规则**：分片 MD5 用**大写 hex**、`\n` 连接后再 MD5；单分片直接文件 MD5；空文件也算单分片。
6. **分片下限 1 MiB**：即使传入更小 `sliceSize`，实际 `chunkSize` 也被抬到 1 MiB；`initMultiUpload` 的 `sliceSize` 用抬升后的值。
7. **PUT 头透传**：`requestHeader` 是 URL 编码串，需整体解码再按 `&`/首个 `=` 拆分；aiohttp 下别用它的 `Host`/`Content-Length` 覆盖自动值。
8. **目录名规整**：层级名中 `/`、`\` 会被替换成 `_`；上传/列版本的目录名必须走同一 `normalizeFolderName` 才能命中。
9. **建目录候选全试**：5 个候选的“成功”不可靠（接口可能返回业务码 0 但未创建），必须 `listFolders` 刷新后按名字精确命中才算成功。
10. **列版本目录不存在不是错误**：返回 `exists:false` 而不是抛异常；上层把它当“无版本”。
11. **下载有 4 级直链回退**：前两级 openapi（需要 sessionKey），后两级 api 签名（需要 accessToken）；attempts 要保留便于排障。
12. **分享兜底退出码恒 0**：Python 侧不能用 returncode 判断失败（`_resolve_share_via_js` 已处理）。
13. **Node `.js` 优先且不因 ESM 失败降级**：只有 `.js` 文件不存在才用 `.cjs`，而 `.cjs` 只支持 upload（已知问题）。
14. **相对路径**：本地文件路径按 Node `path.resolve` 语义（相对 cwd）解析；下载会 `mkdir -p` 父目录。
15. **回退不要重跑上传**：有副作用；`auto` 模式只对“实现不可用”回退，见 §9.3/§10.6。

---

## 附录 A：常量 / 环境变量速查

| 名称 | 值/默认 | 说明 |
| --- | --- | --- |
| `WEB_URL` | `https://cloud.189.cn` | openapi / 网页接口 |
| `API_URL` | `https://api.cloud.189.cn` | 签名 API |
| `UPLOAD_URL` | `https://upload.cloud.189.cn` | 上传域 |
| `APP_KEY` | `600100422` | openapi 签名/请求头 |
| `ROOT_FOLDER_ID` | `-11` | 云盘根目录 |
| `CLOUD_SAVE_ROOT_FOLDER` | `freedeckCYCloudSaves` | 存档根目录 |
| `DEFAULT_SLICE_SIZE` / `MIN_SLICE_SIZE` | 10 MiB / 1 MiB | 分片大小/下限 |
| `PAGE_SIZE` / `MAX_FOLDER_PAGES` / `MAX_FILE_PAGES` | 60 / 20 / 30 | 列表分页 |
| `UPLOAD/LIST/DOWNLOAD_TIMEOUT_SECONDS` | 360 / 180 / 600 | 编排超时 |
| `FREEDECKCY_NODE_BIN` | 空 | node 可执行文件覆盖（已有） |
| `FREEDECKCY_CLOUD_IMPL`（建议） | `auto` | `auto` / `python` / `node` |
| `FREEDECKCY_SHARE_IMPL`（建议） | `auto` | `auto` / `python` / `node` |
| `RUNTIME_ONLY`（打包/下载运行时用） | 空=全部 | `aria2,7z` 可跳过 node（与本协议配套的打包改动） |
| `FREEDECKCY_TLS_CA_FILE` / `SSL_CERT_FILE` | 空 | TLS CA 覆盖（`build_tls_context`，已有） |

## 附录 B：参考向量（已验证）

> 生成方式：直接调用 `py_modules/node_fallback/tianyi_cloud_upload.js` 中的同款 Node 公式（Node v24.21.0），
> 再用 `cloud_crypto.py` 复算比对，双向一致。可直接用于离线单测；RSA 夹具用测试私钥做“加密→私钥解密回原文”验证
> （与 `tests/test_cloud_crypto.py` 中确定性生成密钥的 python↔node 双向对拍等价）。

### B.1 MD5 签名（`Timestamp=1700000000000`、`AppKey=600100422`）

```text
# openapi GET listFiles（含 7 个业务参数）
signText = AppKey=600100422&descending=true&folderId=-11&iconOption=5&mediaType=0&orderBy=lastOpTime&pageNum=1&pageSize=60&Timestamp=1700000000000
md5      = c2665d29e12481e25c1fa25923f17dd2

# openapi POST createFolder
signText = AppKey=600100422&folderName=freedeckCYCloudSaves&parentFolderId=-11&Timestamp=1700000000000
md5      = 38479e1c117f857d74a6d4e604acabc7

# apiSigned getFileDownloadUrl（fileId=1234567890, dt=1, AccessToken=ACCESS_TOKEN_SAMPLE）
signText = AccessToken=ACCESS_TOKEN_SAMPLE&dt=1&fileId=1234567890&Timestamp=1700000000000
md5      = b9c06197f5dc7025d754b13b4d5d96a4

# apiSigned generateRsaKey（无业务参数）
signText = AccessToken=ACCESS_TOKEN_SAMPLE&Timestamp=1700000000000
md5      = 106fcf81761dfeb2e0902497d4e31804
```

### B.2 HMAC-SHA1

```text
text = SessionKey=SK123&Operate=GET&RequestURI=/person/initMultiUpload&Date=1700000000000&params=deadbeef
key  = 0123456789abcdef
hex  = 54fae810673e4a874b46b14522b61480d68ee301
```

### B.3 AES-128-ECB + PKCS#7

```text
# FIPS-197 C.1（无填充对照）
key   = 000102030405060708090a0b0c0d0e0f
plain = 00112233445566778899aabbccddeeff
ct    = 69c4e0d86a7b0430d8cdb78070b4c55a

# initMultiUpload 表单明文（本串为纯 ASCII，长度 94 字节，PKCS#7 补 2 字节 → 96 字节 = 6 块）
plain = parentFolderId=-11&fileName=freedeckCY-test.7z&fileSize=1048576&sliceSize=10485760&lazyCheck=1
key   = 0123456789abcdef
hex   = f7d24fd17610395e39f995e8035c1e7ad6d13fc8fa073d83bf904df962129eefa2dc9d7e5c705709deafe21e26a7ba1e
        9880317acf530577f0d2ae93583c0eb5553285c7acb69db8c4e6a6663f1ff4597e8bf80af33ce0d682499bc5d4aa1ec3
md5(plain) = 1bb4759ce0a0336dd81543349b29f145
```

### B.4 RSA 测试密钥（**仅测试夹具，禁止用于生产**）

```text
# 512-bit, e=65537；pubKey 为服务端同款 SPKI(DER).base64
spki_b64 = MFwwDQYJKoZIhvcNAQEBBQADSwAwSAJBANVGNBt2FXL22pQG/Ay2z5g0egiOYrvOyt5B7xWGSkxFadx5dR6xDgRgCHSnjS7iEfdjcXDZ/O/peZj+FC8nY/MCAwEAAQ==
n_hex    = d546341b761572f6da9406fc0cb6cf98347a088e62bbcecade41ef15864a4c4569dc79751eb10e04600874a78d2ee211f7637170d9fcefe97998fe142f2763f3
e_hex    = 010001
d_hex    = 28187fb95df4e05d3a70b3f374ec7590d6e4ce70fe6cf28ebf44440f96e4a6fbd9f417964a262cc88f1303b1b5d818bcf666075aae68c497cf6983601722e329

# 验证方式：加密 seed="0123456789abcdef" 得到 base64 c；
# 将 c 解码为 k=64 字节大端整数，pow(c_int, d, n) → EM（0x00 0x02 || PS || 0x00 || seed）。
# 该密钥对已用于本文的算法验证（Node 加密 ↔ Python 私钥解密、Python 加密 ↔ Node 私钥解密），
# 可作为离线单测夹具；tests/test_cloud_crypto.py 另用确定性生成密钥做等价的 python↔node 双向对拍。
```

### B.5 分片 MD5（`chunkSize=1048576`，两片：1 MiB 全 0 + 1 字节 0x00）

```text
chunk1 md5_hex_upper = B6D81B360A5672D80C27430F39153E2C   md5_b64 = ttgbNgpWctgMJ0MPORU+LA==
chunk2 md5_hex_upper = 93B885ADFE0DA089CDF634904FD59F71   md5_b64 = k7iFrf4NoInN9jSQT9WfcQ==
fileMd5              = 9587b149ff392ca6887a05d921e73e72   # MD5(1MiB 全 0 + 0x00)，小写 hex
sliceMd5（多分片）    = MD5("B6D81...E2C\n93B88...F71") = 6bc6ffabb53d3bd1941d07cf1ce7d193
单分片时 sliceMd5 == fileMd5
空文件：fileMd5=d41d8cd98f00b204e9800998ecf8427e，md5_b64=1B2M2Y8AsgTpgAmY7PhCfg==
```

## 附录 C：Node 行号锚点（`py_modules/node_fallback/`，基线 783d73c）

| 文件 | 关键区域 |
| --- | --- |
| `tianyi_cloud_upload.js` | 常量 13–19；加密/签名工具 21–95；`ensureSuccessPayload` 97–116；`baseHeaders` 118–125；`requestOpenApi` 127–176；`requestApiSigned` 178–213；`requestJsonGet` 215–230；`listFolders` 232–270；`listFiles` 272–316；建目录/路径 318–451；`getRsaKey` 453–497；`uploadRequest` 499–541；分片 PUT 543–676；下载直链/落盘 678–755；action 编排 757–874；CLI 876–916 |
| `tianyi_cloud_upload.cjs` | 仅 `upload`：常量 8–14；工具 16–120；openapi/api 122–225；`listFolders` 227–265；建目录/路径 267–368；`getRsaKey` 370–414；`uploadRequest` 416–458；分片 460–593；`runUpload` 595–639；CLI 641–670 |
| `tianyi_share_resolver.js` | UA 5–6；文本/JSONP 8–46；深度提取 48–133；请求 135–164；文件映射 166–197；主链路 `run` 199–364；CLI 366–397 |

纯 Python 对照：`py_modules/cloud_crypto.py`、`py_modules/tianyi_cloud_upload.py`、
`py_modules/tianyi_share_resolver.py`、`py_modules/tianyi_client.py`（现有织入层，见 §1/§10.5）。
