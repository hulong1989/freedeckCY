# freedeckCY 剩余业务域拆分方案（REMAINING_FLOW_PLAN）

> 状态：**阶段 3 已完成（v0.44.0）**：3A Login Capture、3B Login、3C Catalog/Cover、3D Panel 均已落地，主文件 5,027 行；阶段 4（tasks/installed/playtime 等）待做。以下保留原始规划作为执行规格。
> 范围：本文件只规划 **登录 / 面板 / 封面目录 / 游玩时长 / 任务队列 / 已安装 / 共享配置 / Save Vault / 本地导入 / 库偏好**
> 这 10 个域、12 个新模块（见 §3/§4）。安装、云存档、诊断/存储、社区等域由并行拆分任务负责，本文只在依赖处引用。
> 目标：纯代码搬迁（mixin 化），**不改公共 RPC / HTTP 契约**，最终让 `py_modules/tianyi_service.py` < 1500 行。

---

## 0. 摘要（TL;DR）

| 项目 | 结论 |
| --- | --- |
| 本计划搬运量 | **216 个方法 / 7,191 行**（当前快照；占主文件约 52%），含 51 行模块级常量 + 4 个类级常量 |
| 新模块 | `login_capture_flow.py`、`login_flow.py`、`catalog_flow.py`、`cover_flow.py`、`panel_flow.py`、`tasks_flow.py`、`installed_flow.py`、`playtime_flow.py`、`library_flow.py`、`local_import_flow.py`、`profiles_flow.py`、`save_vault_flow.py`（均 < 1500 行） |
| 执行顺序 | 阶段 3（P3）4 个 PR：**login_capture → login → catalog+cover → panel**；阶段 4（P4）6 个 PR：**tasks → installed → playtime+library → localimport → profiles → savevault** |
| **硬前置** | `service_common.py` 必须补齐本计划所需 helper/异常（§2.1）。新模块**禁止反向 import `tianyi_service`**，所以 helper 不在 `service_common` 时对应 PR 不能开工 |
| 与 REFACTOR_PLAN 的差异 | capture 先于 login（叶子域先拆）；catalog 推荐拆成 catalog+cover 两文件；P4 顺序调整为 tasks → installed → playtime+library → localimport → profiles → savevault（理由见 §5.1） |
| 行数效果 | 只做本计划：主文件 13,866 → ≈ 6,620 行；叠加 1A/1C/2A/2B 后预计 **850 ~ 1,050 行（< 1500 达标）** |
| patch 面 | 本计划需迁移的测试模块级 patch 约 **37 行**（login 7、tasks 5、installed 7、playtime/library 2、localimport 4、profiles 12、savevault 0；另有约 10 行共享符号需按多模块补 patch），明细见 §7.2 |

---

## 1. 基线快照（必须按方法名锚点使用）

### 1.1 当前工作区事实（2026-12-07 13:2x 实测）

| 指标 | 数值 | 备注 |
| --- | --- | --- |
| `py_modules/tianyi_service.py` | **13,866 行 / 349 个方法**，`class TianyiService` 从 :482 起 | 行号随并行拆分持续漂移，**以方法名为稳定锚点** |
| 模块级区段（1–481） | 导入 ~140 行 + helper/常量/注释 ~340 行 | 1A `service_common` 完整化后该区段应剩 import/re-export ~150 行 |
| 已拆出模块 | `update_flow.py`(363/6)、`mods_flow.py`(1443/57)、`mod_install_flow.py`(935/24)、`mod_profile_flow.py`(463/10)、`community_flow.py`(≈480/20，并发任务刚落地的副产物) | 基类现为 `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin)` |
| `service_common.py` | 仅 `_safe_int` / `_is_within_dir` / `_launch_external`（1A 未完成） | 是本计划的硬前置，见 §2.1 |
| 测试基线 | `pytest --collect-only -q` = **2,844 例**（含并发新增 `tests/test_service_contract.py` 48、`tests/test_community_flow_mixin.py`、`tests/test_cloud_save_plan_apply.py` 52） | 本计划每 PR 后只增不减 |
| 工作区状态 | `M py_modules/tianyi_service.py`、`M py_modules/service_common.py`、`?? py_modules/community_flow.py` 等 | **并行拆分正在进行，本文数字是快照**；动手前先 `git pull --rebase`，冲突时按方法名重新定位 |
| 并行规划稿 | `docs/DIAGNOSTICS_FLOW_PLAN.md`（1C diagnostics，另一并行任务产出；与本文件使用同一 S1 快照） | 两份计划共享 `service_common` 前置与 `tianyi_service.py` 合并热点，按 §8.2 串行合并 |

### 1.2 统计口径

- 「行数」= AST `end_lineno - lineno + 1`（含方法间空行误差 ±1%，与 REFACTOR_PLAN 一致）；
- 「入边 / 出边」= 主文件内 `self.<方法>()` 调用的**调用点数**（不是唯一方法数），只统计「方法 → 方法」直调；
- 社区域已拆为 mixin 后，`profiles_flow` 对社区 4 处 `self._community_*()` 调用属跨 mixin 调用，不再计入主文件内边（§4.10 单列）；
- 行号快照对应 `tianyi_service.py` = 13,866 行、class 从 482 起的那一版。附录 B 给出重新生成方法清单的命令。

---

## 2. 前置条件与依赖

### 2.1 硬前置（1A）：`service_common.py` 必须先在位

新模块不允许 `from tianyi_service import ...`（循环导入），因此**被搬走的方法引用的每个模块级 helper / 常量 / 异常，都必须先落到 `service_common.py`**（或随搬迁目的域模块自带常量，见 §2.2）。按本计划最短路径，1A 至少补齐：

| `service_common` 符号 | 现状（主文件行，快照） | 本计划消费模块 | 其它消费方（外部计划） |
| --- | --- | --- | --- |
| `_describe_exception` | :143–147 | panel、tasks、installed | core、install |
| `_now_wall_ts` | :269–271 | 10 个模块（除 panel、library） | core、install/cloud 全家 |
| `_dir_size_bytes` | :323–338 | installed | install |
| `_format_size_bytes` | :341–352 | catalog、cover、tasks、installed | install、install_post |
| `_format_playtime_seconds` | :355–364 | playtime、installed | — |
| `_format_hours_value` | :367–378 | cover（HLTB） | — |
| `_task_to_view` | :391–413 | panel、tasks | core、install、diagnostics |
| `_is_terminal` | :416–418 | panel、tasks | core、install |
| `_redact_text` | :465–471 | catalog、cover、tasks、installed | install、diagnostics、install_post；**`tianyi_http.py:15` 公共契约，必须从 `tianyi_service` 继续可导入** |
| `LocalWebNotReadyError` | :421–427（7 行异常类） | login_capture | **`main.py:16` / `tianyi_http.py:15` 公共契约**，1A 必须搬入 `service_common` 并由主文件 re-export |
| `_safe_int` / `_is_within_dir` / `_launch_external` | 已在 `service_common` | 全部 | 保持签名/行为不变 |
| `COMMUNITY_BANNED_MESSAGE` | 已在 `community_flow.py`（并发任务完成） | profiles | `main.py:16` 契约，主文件 re-export 已就位 |

> **启动闸门**：上表中任一符号未在 `service_common` 时不得启动对应 PR；不要在新模块里「复制一份 helper」——那会造成两份实现漂移。
> 1A 完成后 `tianyi_service.py` 顶部 import 面保持两类：本文件仍用到的 + 为兼容 re-export 的（`# noqa: F401`），见 REFACTOR_PLAN §3.4。

### 2.2 常量归属（本计划域内）

本计划域的模块级常量**没有被任何测试直接读取或 patch**（已对 `tests/` 全量检索核对），因此不涉及 REFACTOR_PLAN §3.5 的「常量值拷贝导致 patch 失效」坑，可随归属模块搬运：

| 常量 | 当前行（快照） | 归属模块 |
| --- | --- | --- |
| `TASK_RETENTION_SECONDS`、`TASK_SYNC_ERROR_THRESHOLD` | :150、:156 | `tasks_flow.py` |
| `PANEL_TASK_REFRESH_TIMEOUT_SECONDS`、`PANEL_POLL_MODE_*`(3)、`PANEL_TASK_REFRESH_*`(3)、`PANEL_INSTALLED_*`(3) 共 10 个 | :151、:191–199 | `panel_flow.py`（**例外**：`PANEL_POLL_MODE_IDLE` 被 core `__init__` 使用，主文件改为 `from panel_flow import PANEL_POLL_MODE_IDLE`） |
| `CDP_ENDPOINT_PORTS`、`TIANYI_HOST_KEYWORDS`、`CAPTURE_LOOP_WINDOW`、`CAPTURE_LOOP_CORE_HOSTS`、`COOKIE_CAPTURE_SOURCES`、`COOKIE_DB_MAX_ROWS`、`QR_CA_CANDIDATE_FILES`（6 行字面量）、`LOCAL_WEB_READY_TIMEOUT_SECONDS`、`LOCAL_WEB_PROBE_TIMEOUT_SECONDS` | :166–167、:171–176、:206–211 | `login_capture_flow.py` |
| `QR_LOGIN_SESSION_TIMEOUT_SECONDS`、`QR_LOGIN_HTTP_TIMEOUT_SECONDS`、`CAPTURE_DEFAULT/MIN/MAX_TIMEOUT_SECONDS`、`QR_STATUS_*`(5) 共 10 个 | :168–170、:177–178、:201–205 | `login_flow.py`；`QR_STATUS_SUCCESS` 被 login_capture 使用，由 `login_capture_flow` **从 `login_flow` 导入**（同域单向 import，1 行；capture 先拆时暂留主文件，login PR 落地后切换） |
| `CATALOG_COVER_*`(4)、`PROTONDB_HTTP_TIMEOUT_SECONDS`、`HLTB_*`(7) 共 12 个 | :179–190 | `cover_flow.py` |
| `PLAYTIME_SESSION_MAX_SECONDS`、`PLAYTIME_STALE_SESSION_SECONDS` | :262–263 | `playtime_flow.py` |
| `LIBRARY_RECENT_LIMIT` | :265 | `library_flow.py` |
| `CLOUD_SAVE_INSTALL_FALLBACK_DIRS`（7 行）、`CLOUD_SAVE_SCAN_MAX_DEPTH` | :251–258 | **共享常量**：cloud_path 与 savevault 都用；建议 1A 统一放 `service_common.py`；若 1A 未包含，则随 P2 云存档被 `cloud_path_flow.py` 定义，`save_vault_flow.py` 从 `service_common`/`cloud_path_flow` 单向 import |
| 类级常量 `SAVE_VAULT_DIRNAME` / `DOWNLOAD_QUEUE_FILENAME` / `LOCAL_IMPORT_SUBDIR` / `BACKUP_FILE_PREFIX` | :12257–12260（类体内） | 随 `local_import_flow.py` 的 `LocalImportFlowMixin` 类体搬运（`self.XXX` / `cls.XXX` 解析不变） |

> 若 1A 选择「83 个模块级常量统一进 `service_common`」（REFACTOR_PLAN §5.1 原方案），则上表改为新模块 `from service_common import ...`；两种方案二选一，**不要同时保留两份**。

### 2.3 软前置 / 可与本计划并行的域

| 计划 | 与本计划的关系 | 建议 |
| --- | --- | --- |
| 1A `service_common` | **硬前置**（§2.1） | 最先落地；P3/P4 全部依赖 |
| 1C diagnostics+storage | 与本计划无互相 import；通过 `self.` 调用（diagnostics 调 localimport 的 `_download_queue_state_path`/`_feature_bool`） | 可与 P3 并行；并行规划稿见 `docs/DIAGNOSTICS_FLOW_PLAN.md`；两个 PR 不要同时改 `tianyi_service.py` 同一区段 |
| 1D community | ✅ 已由并行任务落地 `community_flow.py`；profiles 依赖其 `self._community_*` 与 `COMMUNITY_BANNED_MESSAGE` | 本计划按现状对接 |
| 2A install / 2B cloud save | P4 的多个域通过 `self.` 调用它们（tasks→install、installed→install_post、localimport→install_post、savevault→cloud_path） | 技术上不阻塞（方法留在主类也能 `self.` 解析）；但建议 2A/2B 先于 P4 合入，减少「跨 PR patch 目标迁移」的交叉 |
| 本计划 P3 | 只需 1A；不依赖 1C/1D/2A/2B | 可与 2A/2B 并行开发，合并顺序串行（§8） |
| 本计划 P4 | 依赖 1A + P3；savevault 还需 `cloud_path_flow` 的 10 个 helper 与 `CLOUD_SAVE_*` 共享常量（2B）；localimport 需 install_post 的 `_derive_display_title_for_steam`（2A） | 按 §5 顺序 |

### 2.4 状态归属（v1 不搬状态）

REFACTOR_PLAN §3.3 的规则继续适用：**`__init__`（当前 :485–620 附近，约 136 行）一行不改**，所有实例状态留在主类；本计划域用到的状态均为既有属性，仅读写：

| 模块 | 读取/写入的既有实例状态 |
| --- | --- |
| login / login_capture | `store`（login/baidu_login/baidu_openapi）、`plugin`、`_qr_login_lock/state/context`、`_capture_lock/state/task`、`_baidu_qr_lock/session`、`_baidu_device_lock/login` |
| panel | `_panel_cache_lock`、`_panel_tasks_cache(_at)`、`_panel_installed_cache(_at)`、`_panel_last_expensive_refresh_at`、`_panel_last_mode`、`_panel_last_active_tasks`、`_refresh_lock`、`store`、`catalog` |
| catalog / cover | `_cover_cache_path`、`_catalog_cover_cache(_lock)`、`_hltb_cache(_lock)`、`_catalog_update_notice`、`_catalog_auto_update_task`、`catalog`、`store`、`plugin` |
| tasks | `_refresh_lock`、`_task_sync_misses`、`_aria2_path_index`、`_readd_attempts`、`_panel_tasks_cache(_at)`、`_panel_last_active_tasks`、`aria2`、`store`、`catalog` |
| installed | `store`、`catalog`、`plugin_dir` |
| playtime | `_playtime_lock`、`_playtime_sessions`、`store`、`catalog` |
| library | `store`、`catalog` |
| profiles | `store`、`plugin_dir`、`_steam_restart_pending` |
| localimport | `store`、`plugin`、`plugin_dir`、`catalog` + 4 个类级常量 |
| savevault | `store`（只读；路径/状态目录全部走 localimport helper） |

---

## 3. 域总表（快照口径）

| # | 目标模块 | 方法数 | 行数 | 物理块（快照行号，非连续） | 入边 | 出边 | 关键方法 / 备注 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `login_capture_flow.py` | 29 | 1,096 | 11121–12244（连续） | 48 | **0** | 纯叶子域：出边 0，最先拆 |
| 2 | `login_flow.py` | 33 | 886 | 990–1431、1832–2306 | 11 | 56 | 出边 46 指向 login_capture；`clear_login` 跨调云存档 2 处 |
| 3 | `catalog_flow.py` | 13 | 350 | 622–635、2309–2653、7007–7010 | 1 | 3 | `_auto_update_catalog`/`clear_catalog_update_notice` 物理位置分散 |
| 4 | `cover_flow.py` | 19 | 664 | 2655–3336（连续） | 12 | 1 | 入边来自 tasks/playtime/installed/install_post/panel |
| 5 | `panel_flow.py` | 7 | 199 | 784–988（连续） | **33** | 6 | 全文件入边最高，P3 最后拆 |
| 6 | `tasks_flow.py` | 24 | 667 | 6950–7005、7161–7463、7519–7848 | 16 | 20 | 中间 7465–7517 属 install（`_schedule_post_process_task`/`_run_post_process_task`）不搬 |
| 7 | `installed_flow.py` | 14 | 641 | 7850–7890、7943–8290、9285–9618 | 19 | 23 | 中间 7890–7942 属 install（`_remove_installed_record_in_memory`/`_can_remove_install_path`）不搬 |
| 8 | `playtime_flow.py` | 10 | 505 | 1433–1830、13658–13772 | 11 | 13 | 统计尾部与 profiles 尾部相邻（13658–13772 / 13779–13866） |
| 9 | `library_flow.py` | 7 | 79 | 8325–8409 | 2 | 1 | 与 playtime 同 PR 最省事 |
| 10 | `local_import_flow.py` | 14 | 523 | 12257–12808（含类级常量） | 18 | 6 | 被 savevault 15 次调用；须先于 savevault |
| 11 | `profiles_flow.py` | 31 | 907 | 8415–9276、13779–13866 | 14 | 4* | *另有 4 处 `self._community_*()` 跨 mixin 调用 |
| 12 | `save_vault_flow.py` | 15 | 674 | 12814–13506（连续） | **0** | **28** | 出边全文件最高，必须最后拆 |
| — | 合计 | **216** | **7,191** | — | — | — | 另有 51 行模块级常量 + 4 行类级常量随迁 |

> 与 REFACTOR_PLAN §7/§8 的差异：
> 1) 登录拆两块不变，但建议 **login_capture 先于 login**（capture 出边 0，是「mods 式」低风险第一刀）；
> 2) catalog 推荐拆 `catalog_flow.py`（数据/更新）+ `cover_flow.py`（封面/HLTB），单文件方案（≈1,080 行）也可行，但 cover 的 12 张入边与测试面更独立，拆开更易审；
> 3) P4 顺序由「4A tasks → 4F localimport → 4B installed → 4C+4G → 4D profiles → 4E savevault」调整为 **tasks → installed → playtime+library → localimport → profiles → savevault**（理由见 §5.1；mixin 之间无强制先后，顺序只影响 patch 迁移交叉面）。

---

## 4. 逐域规格

> 通用约定（每块都适用，后文不再重复）：
> 1. 新文件 docstring 用 REFACTOR_PLAN §3.1 模板（「从 tianyi_service.TianyiService 拆出的第 N 块…只依赖 `self.<状态>` 与 `service_common` 纯函数；不反向 import tianyi_service，也不 import 其它 `*_flow`」）；
> 2. 类名 `<Domain>FlowMixin`；`tianyi_service.py` 只改三处：顶部 `from <module> import <Mixin>`、类声明基类追加、删除对应方法块/常量；
> 3. `@staticmethod` / `@classmethod` 原样搬运；跨 mixin 协作一律 `self.xxx()`；
> 4. 新文件内 `TianyiService.` 零引用（附录 B 命令断言），类限定引用按下文「兼容改动」逐条处理；
> 5. **拆分 PR 只允许移动 + import + 引用改名，行为修复单独 PR。**

### 4.1 `login_capture_flow.py` / `LoginCaptureFlowMixin`（29 方法 / 1,096 行）

- **物理块**：:11121–12244 连续（当前快照，位于本地导入/存档块之前）。
- **方法清单**（按文件顺序，行号=快照）：

| 子块 | 方法（起始–结束） |
| --- | --- |
| QR 登录状态机底层 | `_set_qr_login_state`(11121–11146)、`_safe_close_client_session`(11148–11157)、`_close_qr_login_context_locked`(11159–11165)、`_build_qr_ssl_context`(11167–11222)、`_build_qr_headers`(11224–11236)、`_parse_json_like_text`(11238–11249)、`_extract_qr_status_code`(11251–11260)、`_extract_qr_redirect_url`(11262–11275) |
| Cookie 采集（QR 引导） | `_build_tianyi_cookie_from_cookie_jar`(11277–11318)、`_bootstrap_qr_login_context`(11320–11408)、`_finalize_qr_login_success`(11410–11459) |
| 采集状态机 | `_set_capture_state`(11461–11488)、`_normalize_capture_host`(11490–11499)、`_extract_probe_hosts`(11501–11517)、`_is_capture_redirect_loop`(11519–11532)、`_build_capture_diag_payload`(11534–11556)、`_verify_cookie_candidate`(11558–11569)、`_derive_capture_failure_reason`(11571–11593)、`_attempt_capture_sources_once`(11595–11655)、`_capture_loop`(11657–11828) |
| 浏览器采集源 | `_collect_tianyi_cookie_from_cdp`(11830–11935)、`_cookie_db_candidate_paths`(11937–11967)、`_read_cookie_db_rows`(11969–12027)、`_collect_tianyi_cookie_from_cookie_db`(12029–12106)、`_get_all_cookies_from_ws`(12108–12140)、`_build_tianyi_cookie_string`(12142–12159) |
| 本地 Web 探活 | `_ensure_local_web_ready`(12161–12212)、`_peek_local_web_url`(12214–12225)、`_probe_local_route`(12227–12244) |

- **入边 48**：login 46（`start_qr_login`/`poll_qr_login`/`clear_login` 等）、core 1（`shutdown` → `_close_qr_login_context_locked`）、cover 1（`resolve_catalog_cover` → `_build_qr_ssl_context`）。**出边 0**。
- **导入清单**：stdlib `asyncio/json/os/shutil/sqlite3/ssl/tempfile/time`、`pathlib.Path`、`urllib.parse.parse_qs/quote/urlparse`、`aiohttp`、`yarl.URL`；叶子模块 `config`、`tianyi_client`（`TianyiApiError`、`get_user_account`）；`service_common`（`_now_wall_ts`、`LocalWebNotReadyError`）；模块常量（§2.2 的 9 个）。
- **入模块副作用**：无；`_build_qr_ssl_context` 里 `Path(__file__).resolve().with_name("cacert.pem")` 的 `__file__` 指向**新模块目录**（仍在 `py_modules/`，与旧主文件同目录 → 行为不变；新文件必须放 `py_modules/`，不要放子目录）。
- **测试**：tests 中对本域 29 个内部方法**无直接引用/无模块级 patch**。回归跑 `test_baidu_integration.py`(8)、`test_baidu_qr.py`(21)、`test_tls_bundle.py`(2)、`test_service_safety.py`(22)；新增 `tests/test_login_capture_flow_mixin.py`（MRO + 29 方法 hasattr + `LocalWebNotReadyError` 从 `service_common` 导入 + 无反向 import）。
- **风险**：低（叶子域）。唯一注意：`_safe_close_client_session` 的 aiohttp 类型判断、`_capture_loop` 的取消语义保持原样；`LocalWebNotReadyError` 的构造签名（`reason`/`diagnostics`）不得改。

### 4.2 `login_flow.py` / `LoginFlowMixin`（33 方法 / 886 行）

- **物理块**：:990–1431（登录 URL / 天翼态 / 百度网页扫码 / 百度 OpenAPI / 手动 Cookie）+ :1832–2306（天翼扫码 + 采集启停）。playtime 域方法物理上夹在中间（:1433–1830），属正常现象，按方法名搬。
- **方法清单**：

| 子块 | 方法（起始–结束） |
| --- | --- |
| 登录 URL/态 | `get_cloud_login_url`(990–992)、`get_login_url`(994–997)、`get_library_url`(999–1001)、`peek_login_url`(1003–1006)、`peek_library_url`(1008–1010)、`check_login_state`(1012–1028) |
| 百度网页扫码 | `_baidu_web_login_payload`(1030–1036)、`check_baidu_web_login_health`(1038–1050)、`start_baidu_qr_login`(1052–1085)、`poll_baidu_qr_login`(1087–1125)、`cancel_baidu_qr_login`(1127–1130)、`clear_baidu_login`(1132–1138) |
| 百度 OpenAPI | `_baidu_openapi_payload`(1140–1148)、`_baidu_openapi_credentials`(1150–1154)、`get_baidu_openapi_authorize_url`(1156–1164)、`start_baidu_openapi_device_login`(1166–1204)、`poll_baidu_openapi_device_login`(1206–1251)、`cancel_baidu_openapi_device_login`(1253–1256)、`set_baidu_openapi_app`(1258–1279)、`exchange_baidu_openapi_code`(1281–1309)、`clear_baidu_openapi_login`(1311–1320)、`check_baidu_openapi_login_state`(1322–1342)、`_ensure_baidu_openapi_access_token`(1344–1366) |
| 手动 Cookie / 清理 | `save_manual_cookie`(1368–1388)、`clear_login`(1390–1431) |
| 天翼扫码 | `start_qr_login`(1832–1916)、`poll_qr_login`(1918–2127)、`stop_qr_login`(2129–2149)、`get_qr_login_state`(2151–2153)、`get_qr_login_image`(2155–2186) |
| 采集启停 RPC | `start_login_capture`(2188–2281)、`stop_login_capture`(2283–2302)、`get_login_capture_status`(2304–2306) |

- **入边 11**：install 4（`check_login_state`、`_ensure_baidu_openapi_access_token`）、cloud_restore 3、panel 2、cloud_save 1、install_post 1。
- **出边 56**：login_capture 46、panel 8（`_invalidate_panel_cache`）、cloud_save 2（`clear_login` → `_cancel_cloud_save_task`/`_set_cloud_save_state`）。
- **导入清单**：stdlib `asyncio/base64/os/time/uuid`、`urllib.parse.quote`、`aiohttp`；`config`、`baidu_qr`（`BaiduQrError/complete_login/fetch_qr_image/poll_qr/request_qr`）、`baidu_openapi_client`（`BaiduOpenApiError/build_baidu_oauth_authorize_url/exchange_baidu_oauth_code/fetch_baidu_openapi_user_info/poll_baidu_device_token/refresh_baidu_oauth_token/request_baidu_device_code`）、`tianyi_client.TianyiApiError/get_user_account`；`service_common`（`_now_wall_ts/_safe_int`）；常量 10 个（§2.2）。
- **兼容改动**：`clear_login` 对云存档的 2 次 `self.` 调用在 2B 前解析到主类、之后解析到 cloud mixin，均合法；`_build_qr_ssl_context` 等 capture 方法同理。
- **测试**：`test_baidu_integration.py`(8) 为直接测试面，需迁移 **7 行**模块级 patch（§7.2）；新增 `tests/test_login_flow_mixin.py`；回归 `test_service_contract.py`（login 组方法名已冻结）、`test_install_pipeline.py`（`check_login_state` 实例 patch 不迁移）。
- **风险**：中。百度 OpenAPI 状态机是纯内存 + store 写入；`clear_login` 会触发云存档状态清理（行为不变）；patch 迁移清单必须随 PR 提交。

### 4.3 `catalog_flow.py` / `CatalogFlowMixin`（13 方法 / 350 行）

- **物理块**：`_auto_update_catalog` :622–635（构造函数后、生命周期前）；主体 :2309–2653；`clear_catalog_update_notice` :7007–7010（任务域之间）。
- **方法清单**：`_auto_update_catalog`(622–635)、`clear_catalog_update_notice`(7007–7010)、`_parse_catalog_rows`(2309–2316)、`_validate_catalog_csv`(2319–2349)、`_fetch_catalog_csv`(2351–2370)、`_fetch_catalog_signature`(2372–2384)、`_download_catalog_csv`(2386–2391)、`_catalog_update_meta_path`(2394–2395)、`get_catalog_update`(2397–2436)、`update_catalog_csv`(2438–2594)、`_write_catalog_meta`(2597–2610)、`refresh_catalog`(2612–2626)、`list_catalog`(2628–2653)。
- **入边 1**：core `initialize` → `_auto_update_catalog`（后台任务创建；搬走后 `initialize` 里 `self._auto_update_catalog(...)` 走 MRO，行为不变）。
- **出边 3**：panel 2（`update_catalog_csv`/`refresh_catalog` → `_invalidate_panel_cache`）、library 1（`list_catalog` → `_library_prefs_path`）。
- **导入清单**：stdlib `asyncio/hashlib/io/json/os/tempfile/time`、`pathlib.Path`、`aiohttp`；叶子 `catalog_signature`、`config`、`emulator_manager.available_platforms`、`library_prefs.get_library_prefs as _library_get_prefs`、`tianyi_client.build_tls_context`；`service_common`（`_format_size_bytes/_now_wall_ts/_redact_text/_safe_int`）。
- **注意**：`@staticmethod` `_parse_catalog_rows`/`_validate_catalog_csv`/`_catalog_update_meta_path`/`_write_catalog_meta` 原样搬；`update_catalog_csv` 里对 `self.catalog` 的写路径/`_write_catalog_meta` 原子写不变。
- **测试**：`test_catalog_update.py`(6) 全部是**实例 patch**（`_fetch_catalog_csv`/`_fetch_catalog_signature`）→ **零迁移**；`test_library_prefs.py:68` 的 `available_platforms` patch 需为本模块追加 `catalog_flow.available_platforms`（该 fixture 同时支撑 `list_catalog`/`list_my_games`，library PR 再补 `library_flow`）；`test_game_catalog.py`(50)/`test_catalog_platform.py`(12)/`test_json_catalog.py`(9)/`test_catalog_providers.py`(3)/`test_export_remote_catalog.py`(4)/`test_builtin_catalog.py`(1)/`test_committed_catalog_json.py`(3)/`test_catalog_signature.py`(1) 为回归面；新增 `tests/test_catalog_flow_mixin.py`。
- **风险**：低。唯一注意 `_catalog_auto_update_task` 的创建/取消点分别在 `initialize`/`shutdown`（仍在主类），方法搬走不影响。

### 4.4 `cover_flow.py` / `CoverFlowMixin`（19 方法 / 664 行）

- **物理块**：:2655–3336 连续（封面缓存 → 封面解析 → Steam square → ProtonDB → HLTB）。
- **方法清单**：`_load_cover_cache`(2655–2682)、`_save_cover_cache`(2684–2705)、`_catalog_entry_cover`(2707–2733)、`resolve_catalog_cover`(2735–2851)、`_build_catalog_cover_terms`(2853–2879)、`_normalize_cover_text`(2881–2884)、`_pick_catalog_cover_candidate`(2886–2924)、`_extract_store_app_id`(2926–2930)、`_extract_store_cover_url`(2932–2947)、`get_cover_proxy_base`(2949–2956)、`fetch_cover_image`(2958–3025)、`_build_store_square_cover_url`(3027–3032)、`_fetch_protondb_summary`(3034–3055)、`_build_hltb_search_payload`(3057–3091)、`_fetch_hltb_token`(3093–3106)、`_post_hltb_search`(3108–3131)、`_post_hltb_search_legacy`(3133–3151)、`_pick_hltb_candidate`(3153–3197)、`resolve_hltb_stats`(3199–3336)。
- **入边 12**：tasks 4（`_normalize_cover_text`）、playtime 3（`_normalize_cover_text`×2、`resolve_hltb_stats`）、installed 2（`_build_store_square_cover_url`、`resolve_catalog_cover`）、install_post 2（`resolve_catalog_cover`）、panel 1（`get_cover_proxy_base`）。
- **出边 1**：login_capture `_build_qr_ssl_context`（`resolve_catalog_cover` 的封面代理 TLS；capture 先拆后为 mixin 调用）。
- **导入清单**：stdlib `asyncio/hashlib/json/os/re/time`、`urllib.parse.urlparse`、`aiohttp`；`config`、`tianyi_client.build_tls_context`；`service_common`（`_format_hours_value/_now_wall_ts/_redact_text/_safe_int`）；常量 12 个（§2.2）。
- **测试**：模块级 patch 面 **0**；直接相关 `test_cover_proxy.py`(3)、`test_catalog_platform.py`(12)、`test_game_profiles.py`（`resolve_catalog_cover` 实例 patch 不迁移）；回归 `test_diagnostics.py`（`resolve_hltb_stats` 实例 patch，不迁移）；新增 `tests/test_cover_flow_mixin.py`。
- **风险**：低。HLTB/ProtonDB 是外部网络（测试已离线）；`fetch_cover_image` 的 aiohttp 超时/大小限制保持原值。

### 4.5 `panel_flow.py` / `PanelFlowMixin`（7 方法 / 199 行）

- **物理块**：:784–988 连续。
- **方法清单**：`_normalize_panel_mode`(784–794)、`_panel_task_refresh_window`(796–802)、`_panel_installed_refresh_window`(804–810)、`_count_active_tasks`(812–819)、`_invalidate_panel_cache`(821–830)、`get_panel_state`(832–973)、`get_task_center`(975–988)。
- **入边 33（全文件最高）**：tasks 9、login 8、playtime 3、install_post 3、catalog 2、install 2、cloud_path 1、cloud_save 1、core 1（`update_settings`）、installed 1、localimport 1、savevault 1。
- **出边 6**：login 2（`_baidu_openapi_payload`/`get_login_capture_status`）、installed 2（`_build_installed_summary`）、cover 1（`get_cover_proxy_base`）、tasks 1（`refresh_tasks`）。
- **导入清单**：stdlib `asyncio/time`、`dataclasses.asdict`；`config`、`task_center`；`service_common`（`_describe_exception/_is_terminal/_task_to_view`）；常量 10 个（§2.2，`PANEL_POLL_MODE_IDLE` 需主文件 import 回）。
- **注意**：`get_panel_state` 142 行是面板/任务中心测试核心，**只搬不改**；缓存字段仍由 `__init__` 创建；`get_panel_state` 内 `self._refresh_lock`、`self._panel_*` 直接读写保留。
- **测试**：`test_task_center_service.py`(26) 直接使用 `get_task_center`；`test_task_center.py`(115) 是 `task_center.py` 纯模块测试（回归，不受迁移影响）；`test_backend_fixes.py`(23) 部分面板路径；新增 `tests/test_panel_flow_mixin.py`（含 `_invalidate_panel_cache` 入边 smoke：pause/retry 后缓存失效）。
- **风险**：中。入边最高但只是「被调方身份」变化；本 PR 放 P3 最后，此前 login/catalog 已就位，`get_panel_state` 的 5 个跨域调用全部指向 mixin。

### 4.6 `tasks_flow.py` / `TasksFlowMixin`（24 方法 / 667 行）

- **物理块**：:6950–7005（持久化签名/本地路径/大小校验）、:7161–7463（aria2 认领/隔离/重新加下载/刷新）、:7519–7848（暂停/恢复/重试/诊断/兜底/清理）。
  **不搬**：:7465–7517 的 `_schedule_post_process_task`/`_run_post_process_task`（属 2A install；tasks PR 跳过该段，保持物理删除不连续）。
- **方法清单**：

| 子块 | 方法（起始–结束） |
| --- | --- |
| 持久化/校验 | `_tasks_persist_signature`(6950–6966)、`_task_local_path`(6968–6975)、`_file_matches_expected_size`(6977–6986)、`_verify_downloaded_file`(6988–7005) |
| 恢复/隔离 | `_try_recover_task`(7161–7195)、`_quarantine_download_file`(7197–7215)、`_readd_task_download`(7217–7347) |
| 刷新 | `refresh_tasks`(7349–7352)、`_refresh_tasks_locked`(7354–7463) |
| RPC 操作 | `pause_task`(7519–7529)、`resume_task`(7531–7541)、`pause_all_tasks`(7543–7554)、`resume_all_tasks`(7556–7567)、`retry_all_failed_tasks`(7569–7603)、`apply_saved_download_speed_limit`(7605–7613)、`set_download_speed_limit`(7615–7623)、`remove_task`(7625–7641)、`retry_task`(7643–7691)、`_has_alternate_source`(7693–7713)、`diagnose_task`(7715–7755)、`_catalog_provider_key`(7758–7766)、`retry_task_with_fallback`(7768–7808)、`_find_task`(7810–7818)、`_cleanup_tasks`(7820–7848) |

- **入边 16**：install_post 10（`_task_local_path`/`_file_matches_expected_size`/`_quarantine_download_file`/`_readd_task_download`）、install 3、core 2、panel 1。
- **出边 20**：panel 9（缓存失效/计数）、install 7（post-process 调度、`start_install`、百度直链）、cover 4（`_normalize_cover_text`）。
- **导入清单**：stdlib `asyncio/time`；`config`、`aria2_manager.Aria2Error`、`tianyi_client`（`fetch_access_token/fetch_download_url/probe_resume_support`）、`tianyi_store.TianyiTaskRecord`；`service_common`（`_describe_exception/_format_size_bytes/_is_terminal/_now_wall_ts/_redact_text/_safe_int/_task_to_view`）；常量 2 个。
- **测试**：`test_resume_probe.py`(10) 直接测 `_readd_task_download`，需迁移 **5 行** patch（§7.2）；sims `test_aria2_fault_sim.py`(8)/`test_install_sim.py`(5)/`test_sevenzip_sim.py`(8)/`tests/sim/support.py` 中 `fetch_download_url` 等 patch 属 install 路径（2A 迁移），tasks 路径由本 PR 在自己的测试行核对；`test_install_reliability.py`(22)/`test_backend_fixes.py`(23) 为实例 patch，不迁移；新增 `tests/test_tasks_flow_mixin.py`。
- **风险**：中。`refresh_tasks` 是面板/维护主循环入口（core 调 2 次、panel 调 1 次），但 `self.` 解析不变；`_readd_task_download` 会请求网络（测试已 patch）；下载文件隔离行为不得变。

### 4.7 `installed_flow.py` / `InstalledFlowMixin`（14 方法 / 641 行）

- **物理块**：:7850–7890（summary/`_find_installed_record`）、:7943–8286 + :8289–8290（记录视图/列表/启动/校验/健康/修复/重装/scan_title）、:9285–9618（`_find_scanned_executable`/`scan_installed_games`/`open_installed_folder`）。
  **不搬**：:7890–7942 的 `_remove_installed_record_in_memory`/`_can_remove_install_path`（只被 `_uninstall_installed_game_impl` 调用，属 2A install）。
- **方法清单**：`_build_installed_summary`(7850–7877)、`_find_installed_record`(7879–7889)、`_installed_record_to_view`(7943–7967)、`list_installed_games`(7969–7992)、`launch_installed_game`(7994–8041)、`verify_installed_game`(8043–8094)、`installed_health_report`(8165–8176)、`repair_installed_game`(8178–8238)、`reinstall_installed_game`(8240–8260)、`reinstall_installed_games`(8262–8286)、`_normalize_scan_title`(8289–8290)、`_find_scanned_executable`(9285–9339)、`scan_installed_games`(9341–9607)、`open_installed_folder`(9609–9618)。
- **入边 19**：playtime 5（`_find_installed_record`）、install 4、panel 2（`_build_installed_summary`）、cloud_path 2、install_post 2、savevault 2、profiles 1、localimport 1。
- **出边 23**：profiles 7（scan/repair 套用 profile override）、install_post 4（`_find_declared_executable`/`_derive_display_title_for_steam`）、cloud_path 4（路径规范化）、cover 2、install 2、playtime 1、library 1（`mark_game_played`）、cloud_save 1（launcher repair）、panel 1。
- **导入清单**：stdlib `asyncio/os/re`、`pathlib.Path`；`config`、`steam_shortcuts`（`add_or_update_tianyi_shortcut`/`list_all_shortcuts_sync`/`resolve_tianyi_shortcut_sync`）、`emulator_manager`（`create_launch_wrapper`/`emulator_name_for_platform`/`ensure_emulator`/`find_rom_file`/`flatpak_installed`）、`tianyi_store.TianyiInstalledGame`；`service_common`（`_describe_exception/_dir_size_bytes/_format_playtime_seconds/_format_size_bytes/_is_within_dir/_launch_external/_now_wall_ts/_redact_text/_safe_int`）。
- **注意**：`_find_installed_record` 是 6 域 30 次调用的公共入口（REFACTOR_PLAN §2.9），本 PR 是 P4 的关键一步：拆完后 playtime/savevault/localimport/install/cloud 的 `self._find_installed_record(...)` 统一走 InstalledFlowMixin。
- **测试**：`test_install_pipeline.py` 需迁移 `_launch_external`(774/811)/`resolve_tianyi_shortcut_sync`(793) 共 3 行；`test_library_prefs.py` 迁移 `_launch_external`(343/368) 共 2 行；`test_game_profiles.py:905/906`（`scan_installed_games` 路径）迁移 `list_all_shortcuts_sync`/`add_or_update_tianyi_shortcut` 2 行（同文件 :780/:808/:857–:861 属 install_post `_auto_register_task_to_steam`，归 2A install，不在本 PR）；`test_reinstall.py`(4)/`test_steam_library.py`(7)/`test_emulator.py`(73) 为回归；新增 `tests/test_installed_flow_mixin.py`。
- **风险**：中。`scan_installed_games` 267 行是最大方法之一且会写 store/Steam 快捷方式；只搬不改；`_launch_external` 从 `service_common` import（已就位）。

### 4.8 `playtime_flow.py` / `PlaytimeFlowMixin`（10 方法 / 505 行）+ `library_flow.py` / `LibraryFlowMixin`（7 方法 / 79 行）

- **playtime 物理块**：:1433–1830（会话/动作/库页时长）+ :13658–13772（统计聚合）。注意 :13779–13866 是 profiles 尾部（评分），同文件相邻但**不属本域**。
- **playtime 方法**：`_installed_record_session_key`(1433–1443)、`_derive_tianyi_launch_token`(1445–1448)、`_snapshot_record_playtime`(1450–1475)、`_resolve_installed_record_by_app_id`(1477–1544)、`_recover_playtime_sessions_from_store`(1546–1580)、`_finalize_active_playtime_sessions`(1582–1627)、`record_game_action`(1629–1743)、`get_library_game_time_stats`(1745–1830)、`_collect_playtime_session_events`(13658–13685)、`get_playtime_stats`(13687–13772)。
- **playtime 边**：入 11（profiles 3、core 2、cloud_path 2、install 1、installed 1、library 1、localimport 1）；出 13（installed 5、panel 3、cover 3、cloud_path 1、localimport 1）。
- **playtime 导入**：`asyncio/re`、`config`、`playtime_stats`、`steam_shortcuts`（`list_tianyi_shortcuts_sync`/`resolve_tianyi_shortcut_sync`）、`tianyi_store.TianyiInstalledGame`；`service_common`（`_format_playtime_seconds/_now_wall_ts/_safe_int`）；常量 2 个。
- **library 物理块/方法**：:8325–8409：`_library_prefs_path`(8325–8326)、`get_library_prefs`(8328–8330)、`set_game_favorite`(8332–8342)、`set_game_hidden`(8344–8354)、`mark_game_played`(8356–8361)、`_recent_library_game_ids`(8363–8389)、`list_my_games`(8391–8409)。
- **library 边**：入 2（catalog `list_catalog` → `_library_prefs_path`；installed `launch_installed_game` → `mark_game_played`）；出 1（`_recent_library_game_ids` → playtime `_snapshot_record_playtime`）。
- **library 导入**：`asyncio/os`、`config`、`library_prefs`（4 个别名）、`emulator_manager.available_platforms`；`service_common._safe_int`；常量 `LIBRARY_RECENT_LIMIT`。
- **顺序**：建议 **同一 PR**（或相邻 PR）。playtime ↔ installed 双向依赖（playtime 入 5 / installed 入 1），installed 已先拆，本 PR 后两端都落在 mixin。
- **测试**：`test_playtime_stats.py`(61) 是 `playtime_stats.py` 纯模块测试（回归即可，**零 patch**）；`test_library_prefs.py`(14) 直接测 library 方法，需迁移 `available_platforms` patch 1 行（§7.2）；`test_feature_integration.py`(21) fixture 的 `list_tianyi_shortcuts_sync` patch 需在 playtime PR 先补 playtime 模块（profiles/localimport PR 再补各自模块）；新增 `tests/test_playtime_flow_mixin.py`、`tests/test_library_flow_mixin.py`。
- **风险**：低。`_resolve_installed_record_by_app_id` 会读 Steam shortcuts（已通过 `to_thread`），保留；`record_game_action` 是 Steam 启动/退出回调，行为不得变。

### 4.9 `local_import_flow.py` / `LocalImportFlowMixin`（14 方法 / 523 行）

- **物理块**：:12257–12808（类级常量 :12257–12260 + `_feature_*` 工具 + 本地导入全流程），连续。
- **方法清单**：`_feature_bool`(12263–12276)、`_feature_timestamp`(12279–12288)、`_file_sha256`(12291–12300)、`_feature_state_root`(12304–12319)、`_save_vault_root`(12321–12323)、`_download_queue_state_path`(12325–12327)、`_default_backup_output_path`(12329–12341)、`_normalize_backup_output_path`(12343–12351)、`_normalize_scan_roots`(12357–12389)、`scan_local_games`(12391–12439)、`_normalize_local_import_item`(12442–12465)、`_coerce_local_import_items`(12468–12488)、`import_local_games`(12490–12712)、`_create_local_import_shortcut`(12714–12808)。
- **入边 18**：savevault 15（`_save_vault_root`/`_feature_state_root`/`_file_sha256`/`_feature_bool`/`_normalize_backup_output_path`）、diagnostics 2（`_download_queue_state_path`/`_feature_bool`，1C 域）、playtime 1（`_feature_timestamp`）。
- **出边 6**：profiles 2（`_profile_install_overrides`/`_profile_install_launch_options`）、installed 1（`_installed_record_to_view`）、panel 1、playtime 1（`_derive_tianyi_launch_token`）、install_post 1（`_derive_display_title_for_steam`）。
- **导入清单**：stdlib `asyncio/hashlib/os/time`；`config`、`local_import`、`emulator_manager`（`create_launch_wrapper/emulator_status/ensure_emulator`）、`steam_shortcuts`（`add_or_update_tianyi_shortcut`/`list_tianyi_shortcuts_sync`）、`tianyi_store.TianyiInstalledGame`；`service_common`（`_now_wall_ts/_safe_int`）；类常量 4 个随类体搬。
- **兼容改动**：`:12485`（`_coerce_local_import_items` 内）`TianyiService._normalize_local_import_item(...)` → `LocalImportFlowMixin._normalize_local_import_item(...)`（staticmethod，类内引用）。`_feature_*` 是 `@staticmethod`，原样。
- **关键点**：本模块的 `_feature_*`/`_save_vault_root`/`_download_queue_state_path` 是 1C/savevault/playtime 复用的 helper，**必须早于 savevault 拆**；`_derive_tianyi_launch_token`/`_derive_display_title_for_steam`/`_profile_install_*`/`_installed_record_to_view` 都是 `self.` 调用，目标 mixin 已在前序 PR 就位。
- **测试**：`test_local_import.py`(102) 主要是 `local_import.py` 叶模块测试（回归）；`test_feature_integration.py`(21) 需迁移 `_patch_local_shortcut` 的 4 行（`emulator_status/ensure_emulator/create_launch_wrapper/add_or_update_tianyi_shortcut`）与 fixture `list_tianyi_shortcuts_sync` 1 行；新增 `tests/test_local_import_flow_mixin.py`。
- **风险**：中低。`import_local_games` 224 行写入 store/Steam 快捷方式（失败回滚逻辑保留）；`_default_backup_output_path` 的时间戳命名不变。

### 4.10 `profiles_flow.py` / `ProfilesFlowMixin`（31 方法 / 907 行）

- **物理块**：:8415–9276（profile CRUD/应用/共享）连续 + :13779–13866（`_shared_rating_average`/`_shared_profile_tags`/`rate_shared_game_profile` 尾部）。注意 :9277–9284 之后属 storage（1C），:13658–13772 属 playtime，三者相邻但不混搬。
- **方法清单**：

| 子块 | 方法（起始–结束） |
| --- | --- |
| 路径/视图 | `_game_profiles_path`(8415–8417)、`_catalog_entry_for_game`(8419–8439)、`_profile_game_meta`(8441–8470)、`_profile_view`(8473–8499)、`_load_game_profile`(8501–8513)、`_profile_restart_pending`(8515–8520)、`_profile_applied_state`(8522–8574) |
| CRUD | `get_game_profile`(8576–8601)、`update_game_profile`(8603–8645)、`reset_game_profile`(8647–8683)、`_apply_game_profile`(8685–8716)、`_resolve_profile_proton_tool`(8718–8725)、`_build_profile_launch_options`(8727–8734) |
| 应用（PC/模拟器） | `_apply_profile_to_pc`(8736–8809)、`_safe_profile_wrapper_path`(8811–8828)、`_apply_profile_to_emulator`(8830–8914) |
| 安装期 override | `_profile_install_overrides`(8916–8940)、`_profile_install_proton_tool`(8942–8948)、`_profile_install_launch_options`(8950–8956) |
| 共享配置 | `_profile_share_bool`(8963–8969)、`_profile_share_env_key_list`(8972–8990)、`_select_share_env`(8993–9011)、`_shared_profile_view`(9014–9039)、`profile_share_context`(9041–9050)、`share_game_profile`(9052–9114)、`list_shared_game_profiles`(9116–9161)、`apply_shared_game_profile`(9163–9241)、`report_shared_profile`(9243–9276) |
| 评分 | `_shared_rating_average`(13779–13787)、`_shared_profile_tags`(13790–13809)、`rate_shared_game_profile`(13815–13866) |

- **入边 14**：installed 7（scan 套用 profile）、install_post 4、localimport 2、cloud_save 1。
- **出边 4**：playtime 3（`_derive_tianyi_launch_token`）、installed 1（`_profile_game_meta` → `_find_installed_record`）。另有 **4 处跨 mixin 调用**指向 `community_flow`（`_community_request_context`/`_community_nickname`/`_community_safe_int`×2），community 已落地，直接 `self.` 即可。
- **导入清单**：stdlib `asyncio/os/re/shlex`、`pathlib.Path`；`config`、`community_client`、`game_profiles`、`profile_share_client`、`emulator_manager`（`create_launch_wrapper/emulator_name_for_platform/ensure_emulator`）、`steam_shortcuts`（`update_tianyi_shortcut_launch`/`list_tianyi_shortcuts_sync`）、`community_flow.COMMUNITY_BANNED_MESSAGE`；`service_common`（`_is_within_dir/_now_wall_ts/_safe_int`）。
- **兼容改动**：`_shared_profile_view` 是 `@classmethod`，内部 2 处 `TianyiService._shared_rating_average(...)` / `TianyiService._shared_profile_tags(...)` → `cls._shared_rating_average(...)` / `cls._shared_profile_tags(...)`（同 mixin，语义等价）；`_profile_share_bool`/`_profile_share_env_key_list`/`_shared_rating_average`/`_shared_profile_tags` 均为 staticmethod，原样搬。
- **测试**：`test_game_profiles.py` 有约 12 行模块级 patch 需迁移到 `profiles_flow`（`update_tianyi_shortcut_launch` :495/:528/:550/:571/:892/:1288 共 6 行、`ensure_emulator` :610/:676/:1317、`create_launch_wrapper` :625/:717/:1318）；**注意**同文件 :780/:808/:857–:861 走 install_post `_auto_register_task_to_steam`（2A install PR 迁移）、:905–:906 走 installed `scan_installed_games`（本计划 4.2 installed PR 迁移），不属于 profiles PR；`test_shared_profiles.py`(38) 的社区 patch 已由 1D 迁移，**profiles PR 零迁移**；`test_feature_integration.py` 的 `profile_share_client` 是模块对象 patch（不迁移）、`profile_share_context` 是实例 patch（不迁移）；新增 `tests/test_profiles_flow_mixin.py`。
- **风险**：中。`_apply_profile_to_pc`/`_apply_profile_to_emulator` 会写 Steam 快捷方式与 wrapper（测试已 patch）；`COMMUNITY_BANNED_MESSAGE` 从 `community_flow` import，注意不要从主文件反向 import（§2.1 契约由主文件 re-export，不在新模块）。

### 4.11 `save_vault_flow.py` / `SaveVaultFlowMixin`（15 方法 / 674 行）

- **物理块**：:12814–13506 连续（Save Vault 快照索引 + 备份导出/恢复计划）。
- **方法清单**：`_flatten_save_source_paths`(12814–12881)、`_build_save_vault_entries`(12883–12923)、`_discover_save_source_paths`(12925–13006)、`_append_save_vault_empty_snapshot`(13008–13052)、`_save_vault_snapshot_view`(13055–13069)、`create_save_vault_snapshot`(13071–13165)、`list_save_vault`(13167–13212)、`list_save_vault_snapshots`(13214–13216)、`delete_save_vault_snapshot`(13218–13239)、`_normalize_save_vault_allowed_roots`(13241–13272)、`build_save_vault_restore_plan`(13274–13332)、`export_backup`(13338–13382)、`inspect_backup`(13384–13397)、`build_backup_restore_plan`(13399–13427)、`restore_backup`(13429–13506)。
- **入边 0**（REFACTOR_PLAN 标注保持成立）；**出边 28（全文件最高）**：localimport 15、cloud_path 10（`_collect_cloud_save_candidates`/`_normalize_dir_path`/`_normalize_existing_dir`/`_build_cloud_save_match_tokens`/`_dedupe_existing_paths`）、installed 2（`_find_installed_record`）、panel 1（`restore_backup` → `_invalidate_panel_cache`）。
- **导入清单**：stdlib `asyncio/json/os/uuid`；`backup_migrate`、`save_vault`、`emulator_saves.collect_emulator_save_paths`、`tianyi_store.TianyiInstalledGame`、`service_common`（`_now_wall_ts/_safe_int`）；共享常量 `CLOUD_SAVE_INSTALL_FALLBACK_DIRS`/`CLOUD_SAVE_SCAN_MAX_DEPTH`（§2.2）。
- **兼容改动**：`list_save_vault` 内 `TianyiService._save_vault_snapshot_view(...)` → `self._save_vault_snapshot_view(...)`（`_save_vault_snapshot_view` 是 staticmethod，`self.` 调用合法）。
- **测试**：`test_save_vault.py`(88)/`test_backup_migrate.py`(58) 是叶模块测试（回归）；`test_feature_integration.py` 中 `export_backup`/`restore_backup`/`build_backup_restore_plan` 都是**实例 patch**，零迁移；新增 `tests/test_save_vault_flow_mixin.py`；冒烟：`create_save_vault_snapshot` → `list_save_vault` → `build_save_vault_restore_plan`（dry-run）→ `export_backup`/`inspect_backup`/`build_backup_restore_plan`/`restore_backup(dry_run=True)`。
- **风险**：中低。**必须最后拆**：依赖 localimport（15）/cloud_path（10）的 mixin 就位，否则大量 `self.` 目标仍在主类（虽合法，但评审面最大）；恢复/备份接口默认 dry-run 语义不得变，`restore_backup` 恢复后 `store.load()` + `_invalidate_panel_cache(all_data=True)` 保留。

---

## 5. 执行顺序与 PR 拆分

### 5.1 顺序原则与推荐顺序

原则：
1. **叶子优先**：出边 0 / 入边小的域先拆（login_capture 第一刀）；出边极高的域最后拆（savevault 出边 28）；
2. **被调方先于调用方**：capture 先于 login；cover 先于 panel（panel 调 `get_cover_proxy_base`）；installed 先于 playtime/localimport/savevault（三域都调 `_find_installed_record`/`_installed_record_to_view`）；
3. **helper 提供者先于复用者**：localimport 先于 savevault；catalog/cover 先于 tasks/playtime/installed（三者调 `_normalize_cover_text` 等）；
4. **max in-edge 最后**：panel（入边 33）放 P3 末尾；
5. **patch 迁移交叉最小化**：`tasks↔install`、`installed↔profiles/install_post` 的共享导入符号（`fetch_*`、`ensure_emulator` 等）尽量在目标 mixin 都就位后再迁移测试行。

推荐执行序列（`tianyi_service.py` 的合并顺序必须串行）：

```
P3（主文件 13,866 → ≈10,620）
  3.1 login_capture_flow.py            ← 入 48 / 出 0，叶子第一刀
  3.2 login_flow.py                    ← 依赖 3.1
  3.3 catalog_flow.py + cover_flow.py  ← cover 出边指向 3.1
  3.4 panel_flow.py                    ← 入边 33，P3 最后
P4（≈10,620 → ≈6,620）
  4.1 tasks_flow.py                    ← 出边 20（panel/install/cover 都已或即将就位）
  4.2 installed_flow.py                ← 公共入口（入 19/出 23），尽早
  4.3 playtime_flow.py + library_flow.py（同 PR）← 依赖 4.2
  4.4 local_import_flow.py             ← 出边目标 profiles/install_post 在 2A；建议 2A 已合入
  4.5 profiles_flow.py                 ← 共享配置；patch 迁移面最大，放后
  4.6 save_vault_flow.py               ← 出边 28，必须最后
```

> 与 REFACTOR_PLAN §8 的差异理由：§8 把 localimport 放 installed 之前，是基于「helper 归属」；mixin 化后 `self.` 解析与顺序无关，反而 installed 作为 6 域公共入口先拆能让后续 3 个域（playtime/localimport/savevault）的调用尽早落到 mixin，也减少 installed PR 的 patch 迁移交叉。若团队坚持 §8 顺序，本计划内容仍适用（只是 patch 迁移行在 PR 间移动）。

### 5.2 PR 清单与行数预算

| PR | 新文件（类） | 方法/行 | 主文件删除（约） | 新文件预计行数 | 依赖 | 定向测试 | 新增契约测试 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 3.1 | `login_capture_flow.py`（`LoginCaptureFlowMixin`） | 29 / 1,096 + 常量 9 个（14 行） | ≈−1,110 | ≈1,180 | 1A | `test_baidu_integration`(8) `test_baidu_qr`(21) `test_tls_bundle`(2) `test_service_safety`(22) | `test_login_capture_flow_mixin.py` |
| 3.2 | `login_flow.py`（`LoginFlowMixin`） | 33 / 886 + 常量 10 个（10 行） | ≈−896 | ≈960 | 3.1 | `test_baidu_integration`(8) `test_install_pipeline`(31) `test_service_contract`(48) | `test_login_flow_mixin.py` |
| 3.3 | `catalog_flow.py`（`CatalogFlowMixin`）+ `cover_flow.py`（`CoverFlowMixin`） | 13/350 + 19/664 + 常量 12 个（12 行） | ≈−1,026 | ≈400 + ≈725 | 3.1（cover 调 capture） | `test_catalog_update`(6) `test_game_catalog`(50) `test_catalog_platform`(12) `test_json_catalog`(9) `test_catalog_providers`(3) `test_cover_proxy`(3) `test_export_remote_catalog`(4) `test_builtin_catalog`(1) `test_committed_catalog_json`(3) `test_catalog_signature`(1) | `test_catalog_flow_mixin.py` + `test_cover_flow_mixin.py` |
| 3.4 | `panel_flow.py`（`PanelFlowMixin`） | 7 / 199 + 常量 10 个（10 行） | ≈−208 | ≈240 | 3.1/3.2/3.3 | `test_task_center_service`(26) `test_task_center`(115) `test_backend_fixes`(23) | `test_panel_flow_mixin.py` |
| 4.1 | `tasks_flow.py`（`TasksFlowMixin`） | 24 / 667 + 常量 2 个（2 行） | ≈−669 | ≈730 | 1A + 3.x | `test_resume_probe`(10) `test_download_queue`(78，回归) `test_install_reliability`(22) `test_backend_fixes`(23) + sims(21) | `test_tasks_flow_mixin.py` |
| 4.2 | `installed_flow.py`（`InstalledFlowMixin`） | 14 / 641 | ≈−641 | ≈695 | 4.1 | `test_install_pipeline`(31) `test_reinstall`(4) `test_steam_library`(7) `test_library_prefs`(14) `test_game_profiles`(39) | `test_installed_flow_mixin.py` |
| 4.3 | `playtime_flow.py` + `library_flow.py` | 10/505 + 7/79 + 常量 3 个（3 行） | ≈−587 | ≈555 + ≈115 | 4.2 | `test_playtime_stats`(61) `test_library_prefs`(14) `test_feature_integration`(21) | `test_playtime_flow_mixin.py` + `test_library_flow_mixin.py` |
| 4.4 | `local_import_flow.py`（`LocalImportFlowMixin`） | 14 / 523 + 类常量 4 行 | ≈−527 | ≈575 | 4.1/4.2/4.3 + 2A | `test_local_import`(102) `test_feature_integration`(21) | `test_local_import_flow_mixin.py` |
| 4.5 | `profiles_flow.py`（`ProfilesFlowMixin`） | 31 / 907 | ≈−907 | ≈965 | 1D + 4.3 | `test_game_profiles`(39) `test_shared_profiles`(38) `test_feature_integration`(21) | `test_profiles_flow_mixin.py` |
| 4.6 | `save_vault_flow.py`（`SaveVaultFlowMixin`） | 15 / 674 | ≈−674 | ≈725 | 4.4 + 2B | `test_save_vault`(88) `test_backup_migrate`(58) `test_feature_integration`(21) | `test_save_vault_flow_mixin.py` |
| — | 合计 | **216 / 7,191 + 55 行常量** | **≈−7,246** | 12 文件均 < 1,500 | — | — | 12 个契约测试 |

### 5.3 每个 PR 的「固定动作」

1. `tianyi_service.py` 顶部加 `from <module> import <Mixin>`；类声明基类追加（当前 `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin)`，追加到末尾，`UpdateFlowMixin` 保持不动）；
2. 删除对应方法块（按 §4 的区间，注意跳过 install 域的夹层方法）与常量（若 1A 未统一搬）；
3. 主文件仅删「搬走后不再被本文件使用」的 import（每 PR 用 `ruff check --select F401` 局部验证，**不要批量清理**）；
4. 测试 patch 目标迁移（§7.2）+ 新增契约测试 + 扩展 `tests/test_service_contract.py`（`FLOW_MODULES`/`MIXIN_CONTRACT`/方法名快照）；
5. 同步文档（§8）；
6. PR 描述附「patch 目标迁移清单」+ `git diff --color-moved=dimmed-zebra` 抽查「删除行 ≈ 新增行」。

---

## 6. `service_common.py` 最终共享面（本计划视角）

> 完整清单见 REFACTOR_PLAN §5.1；下表只列**本计划消费**的部分，用于 1A 验收对拍。

| 符号 | 类型 | 本计划消费模块 | 备注 |
| --- | --- | --- | --- |
| `_safe_int` | helper | 全部 12 个模块 | 已在 `service_common` |
| `_is_within_dir` | helper | installed（`_find_scanned_executable`）、profiles（`_safe_profile_wrapper_path`） | 已在 |
| `_launch_external` | helper | installed | 已在 |
| `_now_wall_ts` | helper | 10 个模块（除 panel、library） | 1A 必搬 |
| `_describe_exception` | helper | panel、tasks、installed | 1A 必搬 |
| `_dir_size_bytes` | helper | installed | 1A 必搬 |
| `_format_size_bytes` | helper | catalog、cover、tasks、installed | 1A 必搬 |
| `_format_playtime_seconds` | helper | playtime、installed | 1A 必搬 |
| `_format_hours_value` | helper | cover | 1A 必搬 |
| `_task_to_view` | helper | panel、tasks | 1A 必搬 |
| `_is_terminal` | helper | panel、tasks | 1A 必搬 |
| `_redact_text` | helper | catalog、cover、tasks、installed | 1A 必搬；公共契约（`tianyi_http.py`） |
| `LocalWebNotReadyError` | 异常 | login_capture | 1A 必搬；公共契约（`main.py`/`tianyi_http.py`） |
| `COMMUNITY_BANNED_MESSAGE` | 常量 | profiles | 已在 `community_flow`（主文件 re-export） |
| `CLOUD_SAVE_INSTALL_FALLBACK_DIRS` / `CLOUD_SAVE_SCAN_MAX_DEPTH` | 常量 | savevault（+ cloud_path） | 建议 1A 统一放 `service_common` |
| 本计划域常量（§2.2） | 常量 | 各自模块 | 随域搬运；无测试 patch 面 |

**禁止**：新模块里 `from tianyi_service import ...`、`import tianyi_service`；`service_common` 反向 import 任何 `*_flow`/`tianyi_service`。

---

## 7. 测试矩阵与 patch 迁移

### 7.1 每域测试文件（直接受影响 / 回归 / 新增契约）

| 域 | 直接受影响（需迁移 patch 或强相关） | 回归面（跑通即可） | 新增契约测试 |
| --- | --- | --- | --- |
| login_capture | —（无直接单测引用；新增契约测试兜底） | `test_baidu_integration`(8)、`test_baidu_qr`(21)、`test_tls_bundle`(2)、`test_service_safety`(22) | `test_login_capture_flow_mixin.py` |
| login | `test_baidu_integration`(8) | `test_install_pipeline`(31)、`test_service_contract`(48)、`test_cloud_auto`(9) | `test_login_flow_mixin.py` |
| catalog | —（全为实例 patch） | `test_catalog_update`(6)、`test_game_catalog`(50)、`test_catalog_platform`(12)、`test_json_catalog`(9)、`test_catalog_providers`(3)、`test_export_remote_catalog`(4)、`test_builtin_catalog`(1)、`test_committed_catalog_json`(3)、`test_catalog_signature`(1) | `test_catalog_flow_mixin.py` |
| cover | — | `test_cover_proxy`(3)、`test_catalog_platform`(12)、`test_diagnostics`(7) | `test_cover_flow_mixin.py` |
| panel | `test_task_center_service`(26) | `test_task_center`(115)、`test_backend_fixes`(23) | `test_panel_flow_mixin.py` |
| tasks | `test_resume_probe`(10)、sims 中任务路径 | `test_download_queue`(78)、`test_install_reliability`(22)、`test_backend_fixes`(23)、`tests/sim/*`(21) | `test_tasks_flow_mixin.py` |
| installed | `test_install_pipeline`(31)、`test_library_prefs`(14)、`test_game_profiles`(39，部分) | `test_reinstall`(4)、`test_steam_library`(7)、`test_executable_name`(2)、`test_emulator`(73) | `test_installed_flow_mixin.py` |
| playtime | `test_feature_integration`(21，fixture) | `test_playtime_stats`(61)、`test_diagnostics`(7) | `test_playtime_flow_mixin.py` |
| library | `test_library_prefs`(14) | `test_json_catalog`(9，catalog list 路径) | `test_library_flow_mixin.py` |
| localimport | `test_feature_integration`(21) | `test_local_import`(102) | `test_local_import_flow_mixin.py` |
| profiles | `test_game_profiles`(39) | `test_shared_profiles`(38)、`test_feature_integration`(21)、`test_community_governance`(41) | `test_profiles_flow_mixin.py` |
| savevault | —（全为实例 patch） | `test_save_vault`(88)、`test_backup_migrate`(58)、`test_feature_integration`(21) | `test_save_vault_flow_mixin.py` |

### 7.2 模块级 patch 目标迁移清单（按 PR）

> 规则（REFACTOR_PLAN §3.5）：方法体内全局名解析到**方法所在新模块**的 `__dict__`；原 `tianyi_service.<name>` patch 不再生效。
> 实例 patch（`setattr(service, "_xxx", fake)`）**不迁移**；模块对象 patch（`svc_module.aiohttp`/`os`/`profile_share_client` 等）**不迁移**（同一模块对象）。

| PR | 测试文件:行 | 现 patch | 改为 |
| --- | --- | --- | --- |
| 3.2 login | `tests/test_baidu_integration.py:58` | `svc.refresh_baidu_oauth_token` | `login_flow.refresh_baidu_oauth_token` |
| 3.2 login | 同上:158 | `svc.exchange_baidu_oauth_code` | `login_flow.exchange_baidu_oauth_code` |
| 3.2 login | 同上:159 | `svc.fetch_baidu_openapi_user_info` | `login_flow.fetch_baidu_openapi_user_info` |
| 3.2 login | 同上:255/256/260/261 | `svc.request_qr`/`fetch_qr_image`/`poll_qr`/`complete_login` | `login_flow.*` |
| 3.2 login | 同上:99/195 | `svc.resolve_baidu_openapi_share_url`/`resolve_baidu_share` | **不属本 PR**：引用点在 install `_build_install_plan` → 由 2A install PR 迁移 |
| 3.3 catalog | `tests/test_library_prefs.py:68` | `svc_module.available_platforms` | 追加 `catalog_flow.available_platforms`（fixture 同时给 `list_catalog`/`list_my_games` 用；library PR 再补 `library_flow`） |
| 4.1 tasks | `tests/test_resume_probe.py:165/166` | `svc_module.fetch_access_token`/`fetch_download_url` | `tasks_flow.*`（同时被 install `_create_tasks_from_plan` 引用 → install PR 还需 patch install 模块；建议抽公共 helper，见下） |
| 4.1 tasks | 同上:179/197/214 | `svc_module.probe_resume_support` | `tasks_flow.probe_resume_support` |
| 4.2 installed | `tests/test_install_pipeline.py:774/811` | `svc_module._launch_external` | `installed_flow._launch_external`（from `service_common` import） |
| 4.2 installed | 同上:793 | `svc_module.resolve_tianyi_shortcut_sync` | `installed_flow.resolve_tianyi_shortcut_sync` |
| 4.2 installed | `tests/test_library_prefs.py:343/368` | `svc_module._launch_external` | `installed_flow._launch_external` |
| 4.2 installed | `tests/test_game_profiles.py:905/906` | `list_all_shortcuts_sync`/`add_or_update_tianyi_shortcut` | `installed_flow.*`（该用例走 `scan_installed_games`） |
| 4.3 playtime/library | `tests/test_library_prefs.py:68` | `svc_module.available_platforms` | `library_flow.available_platforms`（catalog PR 已为此行加 `catalog_flow.available_platforms`；**两处都要保留**） |
| 4.3 playtime/library | `tests/test_feature_integration.py:75` | `svc_module.list_tianyi_shortcuts_sync` | `playtime_flow.list_tianyi_shortcuts_sync`（profiles/localimport PR 再各补各自模块） |
| 4.4 localimport | `tests/test_feature_integration.py:139–142` | `emulator_status`/`ensure_emulator`/`create_launch_wrapper`/`add_or_update_tianyi_shortcut` | `local_import_flow.*` |
| 4.4 localimport | 同上:75 | `list_tianyi_shortcuts_sync` | 追加 `local_import_flow.list_tianyi_shortcuts_sync` |
| 4.5 profiles | `tests/test_game_profiles.py:495/528/550/571/892/1288` | `update_tianyi_shortcut_launch` | `profiles_flow.update_tianyi_shortcut_launch` |
| 4.5 profiles | 同上:610/676/1317 | `ensure_emulator` | `profiles_flow.ensure_emulator` |
| 4.5 profiles | 同上:625/717/1318 | `create_launch_wrapper` | `profiles_flow.create_launch_wrapper` |
| 4.6 savevault | — | 无模块级 patch | — |

> `tests/test_game_profiles.py` 的行号归属已按实际调用栈核对：:780、:808、:857–:861 属 install_post `_auto_register_task_to_steam`
> （`find_rom_file`/`ensure_emulator`/`setup_emulator`/`create_launch_wrapper`/`add_or_update_tianyi_shortcut`），由 **2A install PR** 迁移；
> :905–:906 属 installed `scan_installed_games`，由本计划 **4.2 installed PR** 迁移；profiles PR 只迁移上表 3 行组。

**跨模块共享导入符号**（多域引用 → 测试可能需要在多个模块上同时 patch）：`add_or_update_tianyi_shortcut`（install_post/installed/localimport）、`create_launch_wrapper` / `ensure_emulator`（cloud_save/install_post/installed/localimport/profiles）、`emulator_status`（diagnostics/install/localimport）、`list_tianyi_shortcuts_sync`（localimport/playtime/profiles）、`resolve_tianyi_shortcut_sync`（cloud_path/install/installed/playtime）、`fetch_access_token`/`fetch_download_url`（install/tasks）、`request_qr`（diagnostics/login）、`available_platforms`（catalog/library）。

建议在每个 PR 里给 `tests/conftest.py` 或该测试文件加一个小 helper（约 10 行）：

```python
def patch_service_symbol(monkeypatch, name, fake, *modules):
    """同一个导入符号被多个 flow 模块引用时，逐模块迁移 patch 目标。"""
    for module in modules:
        monkeypatch.setattr(module, name, fake)
```

> 如果团队不想长期背这个 helper，可单开一个后续 PR 把被 patch 的导入改成 `import steam_shortcuts` + 属性调用（patch 叶模块对象一次覆盖全部），但那不属于「纯移动」PR，不在本计划内。

### 7.3 命令

```powershell
# 定向（示例：阶段 3 login 两块）
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m pytest tests/test_baidu_integration.py tests/test_baidu_qr.py tests/test_tls_bundle.py tests/test_service_safety.py tests/test_service_contract.py -q

# 全量（每 PR 合并前；当前基线 2,844 例，只增不减）
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m pytest -q

# 静态
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m compileall -q main.py py_modules tests
```

---

## 8. 文档 / 版本 / 并发协作

### 8.1 每 PR 文档同步（REFACTOR_PLAN §3.8）

- `docs/ARCHITECTURE.md` + `ARCHITECTURE.en.md`：目录地图 / 分层图增加新 `*_flow.py`；`tianyi_service.py:行号` 引用改方法名锚点；
- `docs/DEVELOPMENT.md` + `.en.md`：测试清单、拆分状态表；
- `CHANGELOG.md`：`## [Unreleased]` → 每个阶段合并后按仓库惯例发版本（建议 P3 → `0.39.0`，P4 → `0.40.0`；若拆成多个 patch 发布则 `0.39.x`/`0.40.x`，与全局 plan 对齐避免版本号冲突）；
- `docs/REFACTOR_PLAN.md`：顶部状态行与 §7/§8 的「待做」→「已完成」；`docs/ROADMAP.md` P0 进度同步；
- 本文件：每阶段完成后更新 §3 表格状态与实际行数。

### 8.2 并发协作规则（当前工作树有多个拆分任务并行）

1. `tianyi_service.py` 是**唯一合并热点**：任何时刻只允许一个拆分 PR「以它为基准」合并；其他分支先 rebase 再合；
2. 每个 PR 的 diff 只应包含：本域方法块删除 + 常量删除（若 1A 未搬）+ 顶部 2 行 import + 类声明 1 行 + 测试/文档；**不要顺手整理其它域代码**；
3. 方法块删除最好按连续区段分多个 commit（如 login 两块、installed 三块），便于 `git diff --color-moved` 核对「移动完整性」；
4. 不在共用工作树里跑整文件格式化（ruff format/black 这类会重排全文件，冲突面爆炸）；只对新增文件跑 lint；
5. 拆分期间**禁止**在 `tianyi_service.py` 上叠行为修复；发现 bug 记 issue，拆分完再修。

---

## 9. 风险清单

| 风险 | 等级 | 场景 | 对策 |
| --- | --- | --- | --- |
| 1A 未就位就开工 | 高 | 新模块反向 import 主文件 / helper 复制两份 | §2.1 启动闸门；契约测试 `NO_REVERSE_IMPORT` 兜底 |
| patch 目标漏迁 | 高 | 测试仍 patch `tianyi_service.<name>`，方法已在新模块 | §7.2 清单 + 每 PR 附录 B 扫描 + 定向测试先红后绿 |
| 跨模块共享符号只 patch 一半 | 中 | 同一导入符号被多个新模块引用 | 用 `patch_service_symbol(*modules)` helper；PR 描述列清单 |
| 类限定引用 NameError | 高（易发现） | profiles 2 处、localimport 1 处、savevault 1 处 `TianyiService.` | §4 兼容改动逐条处理；新模块 grep 断言 0 处 |
| 常量值拷贝 | 中 | 若 1A 把常量放 `service_common`，而新模块又 `from X import CONST` | 常量只在「实际使用模块」或 `service_common` 定义一次（§2.2） |
| 物理块夹层误搬 | 中 | tasks 区段中间夹 install 的 2 个方法；installed 区段中间夹 install 的 2 个 helper；profiles 尾部与 playtime 统计相邻 | §4 已标注「不搬」边界；PR diff 按方法名核对 |
| 行号漂移 | 中 | 并行拆分导致所有行号过时 | 一律以方法名为锚点；附录 B 重新取数 |
| savevault 过早拆 | 中 | 出边 28 全指向未搬 helper | 固定最后；若 2B 未完成则阻塞该 PR（不要用「复制 helper」绕过） |
| 恢复/备份写盘 | 中 | savevault restore 会写文件（默认 dry-run） | 拆分 PR 零逻辑变更；只跑 dry-run 冒烟；真实恢复冒烟单独做 |
| 并发合并冲突 | 中 | 多任务同时改 `tianyi_service.py` | §8.2 串行合并 / rebase / 小 commit |
| 行数超 1500 | 低 | 新文件预估均 < 1,200 | 契约测试加 `test_flow_file_size` ratchet（每文件 ≤ 1500） |

---

## 10. 验收标准

### 10.1 每 PR Gate（全绿才可合并）

- [ ] `pytest -q` 全绿（当前基线 2,844，只增不减）；
- [ ] 本 PR 定向测试文件全绿（§7.1）；新增契约测试文件通过；
- [ ] `git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json` 为空；
- [ ] 新模块源码 grep：无 `import tianyi_service` / `from tianyi_service`、无 `TianyiService.`；
- [ ] `python -m compileall -q main.py py_modules tests` 通过；新文件 `ruff check`（F 规则）通过；
- [ ] 主文件行数 ≤ 上一步 ratchet（阶段 3 结束 ≤ 13,000 的等比目标；本计划建议写成「每 PR 手动下调契约测试里的行数上限」）；
- [ ] 新文件 ≤ 1,500 行；
- [ ] `git diff --color-moved=dimmed-zebra` 抽查「删除方法行数 ≈ 新增方法行数」（排除文件头/import）；
- [ ] 测试 patch 迁移清单已附在 PR 描述。

### 10.2 阶段 Gate

| 阶段 | 主文件行数（相对快照 13,866，其他域不动） | 必须全绿 |
| --- | --- | --- |
| P3 完成 | ≈10,620 | 上述 Gate + login/panel/catalog 定向 + 冒烟：天翼扫码、百度扫码、OpenAPI 授权、面板首屏、目录刷新、封面代理、任务中心 |
| P4 完成 | ≈6,620 | 上述 Gate + 任务暂停/重试/诊断、已安装列表/启动/修复、时长统计、库偏好、本地导入、共享配置、Save Vault 快照/恢复计划/备份 dry-run |
| 与 1A/1C/2A/2B 汇总后 | **< 1,500（预计 850~1,050）** | 全量 + 打包冒烟 + 手工全流程 |

### 10.3 最终状态（对齐 REFACTOR_PLAN §11）

- `tianyi_service.py` 仅保留 `__init__`、`initialize`、`shutdown`、`maintenance_tick`、`get_settings`/`update_settings`、mixin import、re-export 面、class 声明；
- 12 个新文件均 < 1,500 行；`main.py`/`tianyi_http.py`/`py_modules/__init__.py`/`plugin.json` 零 diff；
- 每个阶段单 commit（或少量逻辑 commit）可 `git revert` 回滚；无 `state.json`/manifest 格式变化。

---

## 附录 A：行号预算推导（本计划口径）

| 步骤 | 移出内容 | 累计删除 | 主文件（基线 13,866） |
| --- | --- | --- | --- |
| 起始 | — | — | 13,866 |
| P3.1 capture | 1,096 + 常量 14 | 1,110 | 12,756 |
| P3.2 login | 886 + 常量 10 | 896 | 11,860 |
| P3.3 catalog+cover | 1,014 + 常量 12 | 1,026 | 10,834 |
| P3.4 panel | 199 + 常量 10 | 209 | **10,625** |
| P4.1 tasks | 667 + 常量 2 | 669 | 9,956 |
| P4.2 installed | 641 | 641 | 9,315 |
| P4.3 playtime+library | 584 + 常量 3 | 587 | 8,728 |
| P4.4 localimport | 523 + 类常量 4 | 527 | 8,201 |
| P4.5 profiles | 907 | 907 | 7,294 |
| P4.6 savevault | 674 | 674 | **6,620** |

> 再叠加并行计划：1A（模块级 helper/常量/异常，约 −300）、1C diagnostics/storage（−593）、2A install（−2,042）、2B cloud（−2,726），
> 以及主文件剩余 import/re-export 精简 → 最终约 **850~1,050 行**（与 REFACTOR_PLAN 附录 A 的 ≈471 差异来自统计口径与 settings/生命周期行数，仍满足 <1500）。
> 数字含方法间空行误差 ±5%，落地时以契约测试 ratchet 为准。

## 附录 B：取证 / 检查命令

```powershell
# 1) 重新生成「方法 → 快照行号」清单（行号漂移后重新取数，方法名为锚点）
$env:PYTHONIOENCODING='utf-8'
@'
import ast, io
src = io.open("py_modules/tianyi_service.py", encoding="utf-8").read()
t = ast.parse(src)
cls = [n for n in t.body if isinstance(n, ast.ClassDef) and n.name == "TianyiService"][0]
ms = [n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))]
print("lines", len(src.splitlines()), "methods", len(ms), "class", cls.lineno)
for n in ms:
    print(f"{n.name}\t{n.lineno}\t{n.end_lineno}\t{n.end_lineno-n.lineno+1}")
'@ | & 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -

# 2) 某域方法是否仍在主类（示例：login）
@'
import ast, io
names = {"get_login_url","check_login_state","start_qr_login","poll_qr_login","clear_login"}
t = ast.parse(io.open("py_modules/tianyi_service.py", encoding="utf-8").read())
cls = [n for n in t.body if isinstance(n, ast.ClassDef) and n.name == "TianyiService"][0]
have = {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
print("still in main:", sorted(names & have))
'@ | & 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -

# 3) 新模块边界检查（必须全部为 0 或空）
Select-String -Path py_modules/*_flow.py -Pattern 'import tianyi_service|from tianyi_service'
Select-String -Path py_modules/*_flow.py -Pattern 'TianyiService\.|isinstance\(self, TianyiService\)'

# 4) 测试的模块级 patch 点（每 PR 对照迁移）
Select-String -Path tests/*.py,tests/sim/*.py -Pattern 'monkeypatch\.setattr\((svc_module|tianyi_service|svc)\s*,'

# 5) 主文件行数 / 新文件行数（ratchet 对照；行数以 Python splitlines 为准）
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -c "import io; print(len(io.open('py_modules/tianyi_service.py', encoding='utf-8').read().splitlines()))"
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -c "import glob, io; [print(len(io.open(p, encoding='utf-8').read().splitlines()), p) for p in sorted(glob.glob('py_modules/*_flow.py'))]"

# 注：本机 PowerShell 的 `Get-Content`/`Select-String` 默认按系统 ANSI(GBK) 解码 UTF-8 文件，
#     中文注释的尾字节会吞掉紧随的换行 → 行数会被少计（实测 tianyi_service.py 少 ~180 行）。
#     行数/行号一律以 Python `splitlines()` / AST 为准（即本文件所有行号的统计口径）；
#     需要 PowerShell 读中文时显式 `Get-Content -Encoding UTF8`。

# 6) 契约文件零 diff
git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json
```

## 附录 C：与其它并行计划的接口清单

| 本计划使用的外部能力 | 提供方 | 形式 |
| --- | --- | --- |
| `_find_installed_record` / `_installed_record_to_view` / `_profile_install_*` / `_derive_tianyi_launch_token` / `_derive_display_title_for_steam` | installed / profiles / playtime / install_post 的 mixin | `self.xxx()`（前序 PR 或 2A 后为 mixin；之前留在主类也合法） |
| `_normalize_dir_path` / `_normalize_existing_dir` / `_collect_cloud_save_candidates` / `_build_cloud_save_match_tokens` / `_dedupe_existing_paths` / `CLOUD_SAVE_*` 常量 | 2B cloud_path mixin / `service_common` | savevault 的最后两个依赖 |
| `_invalidate_panel_cache` / `refresh_tasks` / `_count_active_tasks` / `_task_to_view` | panel / tasks mixin | 本计划 P3 先拆 panel（被调方），P4 拆 tasks |
| `_community_request_context` / `_community_nickname` / `_community_safe_int` / `COMMUNITY_BANNED_MESSAGE` | 1D community_flow（已落地） | profiles 的 4 处 `self.` + 1 处常量 import |
| `emulator_status` / `ensure_emulator` / `create_launch_wrapper` / `add_or_update_tianyi_shortcut` / `find_rom_file` / `setup_emulator` / `list_*_shortcuts_sync` / `resolve_tianyi_shortcut_sync` / `update_tianyi_shortcut_launch` / `available_platforms` | 既有叶子模块（`steam_shortcuts` / `emulator_manager` / `emulator_setup`） | 新模块直接 import；测试 patch 目标按 §7.2 迁移 |
