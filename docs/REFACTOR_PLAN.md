# freedeckCY `tianyi_service.py` 渐进拆分方案（REFACTOR_PLAN）

> 状态：**1B（Mods）v0.38.0、1D（Community）v0.39.0、1C（Diagnostics）v0.40.0、2A（Install）v0.41.0、2B（Cloud Save）v0.42.0、3A（Login Capture）v0.43.0 已完成**；阶段 3B/3C/4 待做｜版本基线：`0.43.0`（v0.42.0 已发布，v0.43.0 待发布）
> 目标：把 [`py_modules/tianyi_service.py`](../py_modules/tianyi_service.py)（拆分前 **17,130 行 / 460 个方法**；v0.38.0 后 **14,340 行**；v0.39.0 后 **13,866 行**；v0.40.0 后 **13,226 行**；v0.41.0 后 **11,103 行**；v0.42.0 后 **8,347 行**；v0.43.0 后 **7,232 行**）按职责拆成多个小模块，
> **不改变公共 RPC / HTTP 契约**，最终让 `tianyi_service.py` < 1500 行（对齐 [ROADMAP.md:35-48](ROADMAP.md) 的 P0 验收标准）。
> 行号均指当前工作区文件；拆分后行号会漂移，**请以方法名作为稳定锚点**。文中 `tianyi_service.py:NNNN` 的写法便于本轮评审定位。

---

## 0. 摘要（TL;DR）

| 项目 | 现状 | 目标 |
| --- | --- | --- |
| `tianyi_service.py` | 17,130 行、460 方法、单个 `TianyiService` 类（:572 起） | < 1500 行，只保留编排 / `__init__` / 生命周期 |
| 公共契约 | `main.py` 125 个服务方法调用点、`tianyi_http.py` 50 个；模块级 import 面 10+ 符号 | **一行不改**（`main.py` / `tianyi_http.py` / `py_modules/__init__.py` 零 diff） |
| 测试 | 2894 个用例（当前工作区实测 collect 2894） | 全绿，且每阶段新增契约测试 |
| 拆分节奏 | 已有先例：`update_flow.py`（363 行，v0.26.43） | 4 个阶段（0~3）+ 收尾阶段 4，全部达标需 5 个阶段 |
| **首选第一刀** | ✅ v0.38.0 已完成：`mods_flow.py`（57 方法）/ `mod_install_flow.py`（24）/ `mod_profile_flow.py`（10），均 <1500 行；主文件 17,130 → 14,340 行 | **Mods 域**：91 个方法 / 2732 行（占 15.9%），跨域入边 **0**，测试覆盖 1293 例；拆为 3 个 <1500 行文件（见 §9） |

拆分顺序（按风险从低到高）：

```
阶段 0  护栏（ruff/mypy/契约快照测试）          —— 不改业务代码
阶段 1  公共底座 + 3 个最低耦合 mixin           —— mods（首选）/ diagnostics+storage / community
阶段 2  安装/卸载 + 云存档                      —— 最大、最重状态机，先做 service_common
阶段 3  登录 + 面板 + 封面目录                  —— 登录内部状态机 / 面板是读缓存枢纽 / 目录耦合低
阶段 4  收尾（4 阶段主计划之外，但 <1500 达标必需）—— tasks/installed/profile/savevault/localimport/playtime/library
```

> **重要结论**：ROADMAP 的 4 阶段（0~3）完成后 `tianyi_service.py` 仍有约 **4,400 行**；只有执行阶段 4 才能 < 1500 行。
> 阶段 4 不是"可选优化"，而是验收达标的必要条件，详见 §8。

---

## 1. 基线事实（2026-12-07 实测）

### 1.1 文件结构

| 指标 | 数值 | 说明 |
| --- | --- | --- |
| 总行数 / 字节 | 17,130 行 / 767,743 B | 全仓库最大 Python 文件 |
| 模块级区段 | 1–146 行：导入；149–153：`_describe_exception`；156–312：常量区（模块级常量共 83 个，元组/字典跨行）；314–569：19 个 helper 函数；360/364/492：3 个异常类 | 见 §5.1 `service_common.py` 抽取范围 |
| 业务类 | `class TianyiService(UpdateFlowMixin)` 在 **:572**，类体 572–17130 | 已继承 1 个 mixin（`UpdateFlowMixin`） |
| 方法数 | **460**（含 56 个 `@staticmethod` / `@classmethod`） | `docs/ARCHITECTURE.md:73`、`docs/DEVELOPMENT.md:1318` 写的"约 8000 / 10700 行"已过时 |
| 类级常量 | `:12789-12792`（SAVE_VAULT_DIRNAME 等 4 个）、`:16645`（MOD_PROFILE_FILE_MAX_BYTES） | 随归属域搬迁 |
| 最后方法 | `rate_shared_game_profile()` :17079–17130 | 物理在文件尾，**功能属 profiles 域**，不属于 mods 域（见 §2.9） |

### 1.2 已有拆分先例：`update_flow.py`（必须复用的模式）

v0.26.43（commit `87bd1e2`）把更新检查/下载流程拆成 [`py_modules/update_flow.py`](../py_modules/update_flow.py)：

- 新文件 **363 行 / 6 个方法**，类 `UpdateFlowMixin`；diff 统计：新增 313 行、`tianyi_service.py` 删除 249 行；
- `tianyi_service.py` 只改 **2 处**：顶部 `from update_flow import UpdateFlowMixin` + 类定义 `class TianyiService(UpdateFlowMixin)`；
- 新模块 docstring 明确"**只依赖 `self.plugin` / `self.store` / `self._update_cache`，不反向导入 tianyi_service**"；
- 新增契约测试 [`tests/test_update_flow.py`](../tests/test_update_flow.py)（`issubclass(TianyiService, UpdateFlowMixin)` + `hasattr` 关键方法）；
- **它已经在跨 mixin 调用**：`self._plugin_version()`（diagnostics 域的方法）与惰性属性 `self._update_tls_insecure`（不写 `__init__`，用 `getattr(self, ...)` 兜底）——证明"mixin 之间通过 `self` 互调 + 惰性状态"在本仓库可行。

### 1.3 公共契约面（拆分时"一字不能变"）

1. **Decky RPC 面**：`main.py` 中 125 个不同 `TianyiService` 方法名被直接调用（AST 统计；`main.py` 共 131 个 `async def`）。服务方法名/签名不变，只是归属 mixin。
2. **本地 HTTP 面**：[`py_modules/tianyi_http.py`](../py_modules/tianyi_http.py) 63 个模块级函数、50 个 `_service(plugin).<method>` 调用点。
3. **模块级 import 面**（必须继续可从 `tianyi_service` 导入）：
   - `main.py:16`：`COMMUNITY_BANNED_MESSAGE`, `LocalWebNotReadyError`, `TianyiService`
   - `tianyi_http.py:15`：`LocalWebNotReadyError`, `_redact_text`
   - 测试：`TianyiService`、`TianyiInstalledGame`（5 个文件）、`_describe_exception`、`_is_within_dir`、`PREFLIGHT_MIN_FREE_BYTES`、`BATCH_INSTALL_MAX_GAMES`、`POST_PROCESS_MAX_ATTEMPTS`、`COMMUNITY_BANNED_MESSAGE`、`CLOUD_SAVE_DATE_FORMAT`。
4. **测试的"隐形契约"——monkeypatch 目标**：本项目大量测试通过 `monkeypatch.setattr(tianyi_service, "<模块级名字>", fake)` / `setattr(svc, "<模块级函数>", fake)` 实现离线化。方法搬到新模块后，方法体引用的全局名解析到**新模块的 `__dict__`**，原 `tianyi_service.xxx` 上的 patch 不再生效——这是拆分最大的回归来源，处理规则见 §3.5。实测受影响 patch 点：mods 11、diagnostics 2、community 1、install ~20、login 9、cloudsave 1、profiles ~10；**playtime 与 covers/catalog 为 0**。
5. **打包面**：[`scripts/package.sh`](../scripts/package.sh) 的 `PACKAGE_DIRS=(dist py_modules backend defaults)` 整目录复制 → `py_modules/` 下新增 `.py` 会被自动打进插件包，无需改构建脚本；后端拆分**不需要**重建 `dist/index.js`。

### 1.4 测试基线

- 当前 collect：**2894 tests**（`pytest --collect-only -q` 实测，含 1B/1D 新增契约测试）；
- 全离线：`tests/conftest.py` 注入假 `decky`，不联网、不写 Steam 目录；
- 本仓库已有 `ruff/mypy` 护栏**正在并行落地**（工作树中 `pyproject.toml` 新建、`requirements-dev.txt` 增加 `ruff>=0.6,<1` / `mypy>=1.10,<2`）。本方案阶段 0 与之对齐，不重复建设。

### 1.5 拆分硬约束

- Python 3.12、**仅标准库优先**；新增模块只允许依赖 stdlib + 既有 `py_modules/` 叶子模块，禁止新增运行期第三方依赖；
- 中文 docstring / 注释风格与仓库一致；文件头写清"从 tianyi_service.py 拆出 + 行号锚点"；
- 不改 `main.py`、`tianyi_http.py`、`py_modules/__init__.py`；
- 不改 `state.json` 数据格式、不改云存档 manifest 格式（纯代码搬迁）；
- 不触碰 `.dev/.pydeps/.tmp/.venv/node_modules/dist/dist-artifacts/defaults/runtime`。

---

## 2. 域映射（按职责，不是按物理行）

### 2.0 总览

> "入边/出边" = AST 调用图中该域方法被其它域 `self.xxx()` 调用的次数 / 该域调用其它域的次数（本项目实测）。它决定拆分风险。

| # | 域 | 方法数 | 行数 | 物理区间（方法起始行，非连续） | 入边 | 出边 | 建议阶段 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | install / prepare / start / post-process / group / uninstall | 62 | 2,350 | 6221–6440、6502–7250、7555–7608、8187–8254、10583–11652 | 32 | 20 | 2 |
| 2 | download tasks / aria2 / retry / quarantine | 18 | ≈476 | 7040–7096、7251–7939 | 8 | 35 | 4 |
| 3 | cloud saves（upload / restore / plan / apply / emulator） | 55 | 2,782 | 3439–6220 | 23 | 11 | 2 |
| 4 | login（Tianyi / Baidu / QR / OpenAPI / capture） | 62 | 2,060 | 1080–1522、1922–2398、11653–12793 | 13 | 13 | 3 |
| 5 | playtime / game action | 10 | 519 | 1523–1921、14190–14309 | 11 | 13 | 4 |
| 6 | panel state / cache | 7 | 206 | 874–1079 | **33** | 6 | 3（最后拆） |
| 7 | covers / catalog | 31 | 1,045 | 712–726、2398–3427 | 13 | 4 | 3 |
| 8 | diagnostics / update / storage | 16 | 617 | 8382–8414、9810–9816、10152–10582、14044–14189 | 1 | 2 | 1 |
| 9 | misc：core / settings / installed / library / profiles / community / localimport / savevault / mods | ≈199 | ≈6,500 | 见 §2.9 | — | — | 1/4 |

（update 流程已于 v0.26.43 拆到 `update_flow.py`，不在表内；模块级 helper/常量 571 行单列，见阶段 1A。各行因方法间空行/装饰器归属有 ±1% 统计误差，合计 ≈16,559 类体行 + 571 模块行 = 17,130，预算以阶段实测 ratchet 为准。）

### 2.1 安装 / 准备 / 启动 / 后处理 / 分组 / 卸载

- **物理块**：卸载 6221–6440；安装入口与计划 6502–7039；分组/后处理调度 7107–7250；后处理任务 7555–7608；预检 8187–8254；安装内部实现 10583–11652。
- **关键方法**：`prepare_install` :6502、`start_install` :6520、`batch_install_games` :6581、`create_tasks_for_game` :6640、`_build_install_plan` :6663、`_create_tasks_from_plan` :6930、`_recover_unfinished_install_tasks` :7107、`_install_group_members` :7139、`_maybe_schedule_group_post_process` :7220、`_schedule_post_process_task` :7555、`_run_post_process_task` :7575、`_post_process_completed_task` :10604、`_install_payload` :10866、`_finalize_group_install` :10973、`_auto_register_task_to_steam` :11130、`_auto_register_emulator_to_steam` :11200、`_extract_archive_to_dir` :11537、`_merge_extracted_content` :11587、`preflight_install` :8197、`preview_uninstall` :6242、`uninstall_installed_game` :6268、`_uninstall_installed_game_impl` :6292。
- **共享状态/锁**：`_lock`、`_refresh_lock`、`_install_locks`+`_install_lock_for()` :10583、`_post_process_jobs`、`_post_process_failures`、`_steam_restart_pending`、`_catalog_update_notice`；`aria2`、`seven_zip`、`store`、`catalog`、`plugin_dir`。
- **共享辅助/常量**：异常 `ArchiveRepairScheduled`/`InstallRetryable`、`_disk_free_bytes`、`_format_size_bytes`、`_is_within_dir`、`_is_terminal`、`_share_provider`；`ARCHIVE_SUFFIXES`、`BATCH_INSTALL_MAX_GAMES`、`EXTRACT_FREE_SPACE_MARGIN`、`INSTALL_SPACE_ESTIMATE_FACTOR`、`PREFLIGHT_MIN_FREE_BYTES`；依赖 `tianyi_client`/`baidu_*`/`emulator_*`/`seven_zip_manager`/`steam_shortcuts`。
- **跨域调用**：出 → login 5（`check_login_state`、`_ensure_baidu_openapi_access_token`）、panel 4（`_invalidate_panel_cache`）、profiles 4（安装时套用 profile）、tasks 3、installed 2、covers 2；入 ← **tasks 21**（`refresh_tasks` 大量回调安装末尾逻辑）、core 4、uninstall 1。
- **拆分注意**：全文件**入边第二多、状态最多**的域；必须排在 tasks 之前拆（先装 install 再拆 tasks 时，tasks 里的 `self._maybe_schedule_group_post_process()` 等自动走 mixin）；`uninstall` 依赖 `_install_lock_for`，跟随 install 走。

### 2.2 下载任务 / aria2 / 重试 / 隔离

- **物理块**：任务持久化与校验 7040–7096；恢复/隔离/重新加下载 7251–7438；刷新与操作 7439–7939（其中 `_schedule_post_process_task`/`_run_post_process_task` 7555–7608 按职责划入 install 域）。
- **关键方法**：`_tasks_persist_signature` :7040、`_task_local_path` :7058、`_file_matches_expected_size` :7067、`_verify_downloaded_file` :7078、`_try_recover_task` :7251、`_quarantine_download_file` :7287、`_readd_task_download` :7307、`refresh_tasks` :7439、`_refresh_tasks_locked` :7444、`pause_task`/`resume_task` :7609/:7621、`retry_task` :7733、`_has_alternate_source` :7783、`diagnose_task` :7805、`retry_task_with_fallback` :7858、`_find_task` :7900、`_cleanup_tasks` :7910。
- **共享状态**：`_refresh_lock`、`_task_sync_misses`、`_aria2_path_index`、`_readd_attempts`、`_post_process_jobs`；`aria2`、`store`；`TASK_RETENTION_SECONDS`、`TASK_SYNC_ERROR_THRESHOLD`。
- **跨域调用**：出 **35**（install 21、panel 9、covers 4、installed 1 等）；入 8（install 3、core 1、panel 3、uninstall 1）。
- **拆分注意**：出边最多，且与 install 域呈双向依赖 → 放在 install 之后（阶段 4），避免"两个文件互相调用"的评审错觉（`self` 调用合法，但先拆被依赖方更清晰）。

### 2.3 云存档（上传 / 恢复 / 计划 / 应用 / 模拟器存档）

- **物理块**：3439–6220（连续 2,782 行）：上传状态机 3439–3553、恢复状态机 3554–3690、RPC 状态/列表 3691–3974、恢复计划与应用 3975–4570、路径/前缀/白名单工具 4571–5709、候选发现 5207–5391、下载解压 5392–5466、恢复目标 5467–5709、游戏退出自动上传/gamewatch/指纹/打包/任务主体 5710–6220。
- **关键方法**：`start_cloud_save_upload` :3695、`_run_cloud_save_upload_task` :5955、`list_cloud_save_restore_options` :3751、`list_cloud_save_restore_entries` :3878、`_plan_emulator_save_restore` :3975、`plan_cloud_save_restore` :4081、`apply_cloud_save_restore` :4344、`_collect_cloud_save_candidates` :5207、`_collect_cloud_save_paths_from_proton` :5153、`_build_restore_copy_plan` :5580、`_download_and_extract_cloud_restore_version` :5392、`_maybe_auto_cloud_upload` :5779、`_cloud_save_fingerprint` :5814、`_poll_game_watch` :5765、`_maybe_schedule_launcher_repair` :5710。
- **共享状态/锁**：`_cloud_save_lock`、`_cloud_save_restore_lock`、`_cloud_save_task`、`_cloud_save_state`、`_cloud_save_restore_state/plan`、`_game_watcher`、`_auto_cloud_upload_task`、`_last_auto_cloud_upload_at`、`_launcher_repair_task/done`、`_legacy_backup_migration_done`；`seven_zip`、`plugin_dir`、`store`。
- **跨域调用**：出 → login 4（`check_login_state`）、panel 2、installed 2、playtime 2（`_snapshot_record_playtime`）、profiles 1；入 ← core 5（shutdown/maintenance）、**savevault 10**（复用路径/匹配 helper）、login 2、scan 4、playtime 1、installed 1。
- **拆分注意**：`savevault`（阶段 4）大量复用本域的 `_normalize_dir_path`/`_dedupe_existing_paths`/`_build_cloud_save_match_tokens`/`_collect_cloud_save_candidates`，因此这些 helper 必须先于 savevault 拆出；云存档恢复 `plan/apply` 会真实覆盖文件（ROADMAP §3 已标为 P1 风险），拆分 PR 必须只做"零逻辑变更"，**不要在拆分 PR 里做行为修复**。

### 2.4 登录（天翼 / 百度 / 扫码 / OpenAPI / Cookie 采集）

- **物理块**：登录 URL/态/百度网页扫码/OpenAPI/手动 Cookie 1080–1522；天翼扫码与网页登录采集状态机 1922–2398；扫码/采集内部实现 11653–12793（含本地 Web 探活 helper :12693/:12746/:12759）。
- **关键方法**：`check_login_state` :1102、`start_baidu_qr_login`/`poll_baidu_qr_login` :1142/:1177、`start_baidu_openapi_device_login`/`poll_...` :1256/:1296、`_ensure_baidu_openapi_access_token` :1434、`save_manual_cookie` :1458、`clear_login` :1480、`start_qr_login` :1922、`poll_qr_login` :2008、`get_qr_login_image` :2245、`start_login_capture` :2278、`_bootstrap_qr_login_context` :11852、`_capture_loop` :12189、`_collect_tianyi_cookie_from_cdp` :12362、`_collect_tianyi_cookie_from_cookie_db` :12561、`_ensure_local_web_ready` :12693。
- **共享状态/锁**：`_qr_login_lock/state/context`、`_capture_lock/state/task`、`_baidu_qr_lock/session`、`_baidu_device_lock/login`；`store`、`plugin`；`QR_*`/`CAPTURE_*`/`COOKIE_*`/`TIANYI_HOST_KEYWORDS`；`LocalWebNotReadyError` 异常。
- **跨域调用**：出 → panel 8（`_invalidate_panel_cache`）、cloudsave 2（`clear_login` 清云存档任务）、localweb 3；入 13（panel 2、core 1、install 5、cloudsave 4、covers 1 等）。
- **拆分注意**：登录测试用 `monkeypatch.setattr(svc, "poll_qr", ...)` 等 **9 处模块级 patch**（§3.5）；`LocalWebNotReadyError` 被 `main.py`/`tianyi_http.py` 直接 import，必须保持从 `tianyi_service` 可导入（阶段 1A 移到 `service_common.py` 并 re-export）。

### 2.5 游玩时长 / 游戏动作

- **物理块**：会话与动作 1523–1921（`_installed_record_session_key`、`_derive_tianyi_launch_token`、`_snapshot_record_playtime` :1540、`_resolve_installed_record_by_app_id` :1567、`_recover_playtime_sessions_from_store` :1636、`_finalize_active_playtime_sessions` :1672、`record_game_action` :1719、`get_library_game_time_stats` :1835）；统计 14190–14309（`_collect_playtime_session_events` :14190、`get_playtime_stats` :14219）。
- **共享状态**：`_playtime_lock`、`_playtime_sessions`；`store`、`catalog`；`_format_playtime_seconds`、`PLAYTIME_SESSION_MAX_SECONDS`、`PLAYTIME_STALE_SESSION_SECONDS`；`playtime_stats`、`steam_shortcuts` 模块。
- **跨域调用**：出 → installed 5（`_find_installed_record`）、panel 3、covers 3（`_normalize_cover_text`/`resolve_hltb_stats`）、localimport 1（`_feature_timestamp`）；入 11（core 2、installed 1、profiles 3、library 1、localimport 1、uninstall 1 等）。
- **拆分注意**：测试**无**模块级 monkeypatch（61 例 `test_playtime_stats.py` 几乎全纯函数）→ 测试迁移成本最低；但 `_resolve_installed_record_by_app_id` 与 installed/steam 快捷方式耦合，必须等 installed 域先拆或同期拆。

### 2.6 面板状态 / 缓存

- **物理块**：874–1079（`_normalize_panel_mode`、`_panel_task_refresh_window`、`_panel_installed_refresh_window`、`_count_active_tasks`、`_invalidate_panel_cache` :911、`get_panel_state` :922、`get_task_center` :1065）。
- **共享状态**：`_panel_cache_lock`、`_panel_tasks_cache(_at)`、`_panel_installed_cache(_at)`、`_panel_last_expensive_refresh_at`、`_panel_last_mode`、`_panel_last_active_tasks`；`_refresh_lock`、`store`、`catalog`；`PANEL_*` 常量、`task_center`、`asdict`。
- **跨域调用**：出 6；入 **33（全文件最高）**：tasks 9、login 8、install 4、playtime 3、covers 2、cloudsave 2、settings 1、scan 1、localimport 1、uninstall 1。
- **拆分注意**：`_invalidate_panel_cache` / `_count_active_tasks` 是 6 个域的公共被调方 → 面板必须**最后拆**（阶段 3），且 `get_panel_state` 有 143 行，是面板/任务中心测试的核心；拆出后所有调用改为 `self.` 继承调用，行为不变。

### 2.7 封面 / 目录

- **物理块**：`_auto_update_catalog` :712–726（生命周期里调度）；目录更新/校验/缓存 2398–2744；封面缓存与解析 2745–3116；ProtonDB/HLTB 3124–3427。
- **关键方法**：`_parse_catalog_rows` :2399、`_validate_catalog_csv` :2409、`update_catalog_csv` :2528（159 行）、`refresh_catalog` :2702、`list_catalog` :2718、`_load_cover_cache` :2745、`_save_cover_cache` :2774、`_catalog_entry_cover` :2797、`resolve_catalog_cover` :2825（118 行）、`fetch_cover_image` :3048、`resolve_hltb_stats` :3289（139 行）。
- **共享状态**：`_cover_cache_path`、`_catalog_cover_cache(_lock)`、`_hltb_cache(_lock)`、`_catalog_update_notice`、`_catalog_auto_update_task`；`catalog`、`store`；`CATALOG_*`/`HLTB_*`/`PROTONDB_*` 常量；`game_catalog`/`catalog_signature`/`library_prefs` 模块。
- **跨域调用**：出 4（`_invalidate_panel_cache` ×2、`_library_prefs_path`、`_build_qr_ssl_context`）；入 13（panel 1、tasks 4、installed 2、install 2、playtime 3、core 1）。
- **拆分注意**：**测试模块级 patch 为 0**（`test_catalog_update.py` 全部 patch 实例方法 `service._fetch_catalog_csv` 等）→ 测试迁移成本最低；`_auto_update_catalog` 是 `initialize()` 创建的后台任务，搬走后 `initialize` 里 `self._auto_update_catalog(...)` 仍可用；依赖登录域的 `_build_qr_ssl_context`（跨 mixin `self` 调用合法）。

### 2.8 诊断 / 更新 / 存储

- **update**：已在 `update_flow.py`（363 行 / 6 方法，v0.26.43）——本方案不再动它，只保持 `TianyiService(UpdateFlowMixin)` 基类。
- **diagnostics**：`_plugin_version` :10152、`get_diagnostics` :10169（117 行）、`_runtime_version_check` :10286、`run_diagnostics` :10310（230 行）、`export_diagnostics` :10540、`export_diagnostics_to_downloads` :10563。
- **storage**：`_storage_cleanup_paths` :8382、`scan_storage_cleanup` :8394、`clean_storage_cleanup` :8399、`get_storage_options` :9810、`_empty_download_queue_stats` :14044、`_read_download_queue_snapshot` :14059、`get_download_queue_stats` :14101、`list_download_queue` :14111、`get_emulator_health` :14123、`get_emulator_repair_plan` :14152。
- **共享辅助**：`_redact_text`、`_runtime_arch_name`、`_tail_text`、`_task_to_view`、`_write_private_file`；`_plugin_version` 被 `update_flow.py` 与 `mod_profile_flow` 的 `_plugin_version_safe` 反向调用（`self.` 合法）；storage 的 `_read_download_queue_snapshot` 调 localimport 域的 `_download_queue_state_path`/`_feature_bool`（阶段 4 前仍在本类，`self.` 合法）。
- **跨域调用**：出 2（storage→localimport 2）；入 1（mods→`_plugin_version`）。
- **拆分注意**：`test_diagnostics.py:27-28` patch `tianyi_service._find_steam_root` / `tianyi_service._tail_text`（2 行需迁移到新模块）；其余诊断测试用 `include_network=False` 的结构断言，风险低。

### 2.9 其余域（misc）

#### core / 生命周期（保留在 `tianyi_service.py`，不搬）
`__init__` :575–711（137 行，全部共享状态在此）、`_auto_update_catalog` :712（搬 covers）、`initialize` :727、`shutdown` :754、`maintenance_tick` :802——共 5 个方法 299 行。它们是**跨域编排**（initialize 调安装恢复/时长恢复；maintenance_tick 调任务刷新/后处理/gamewatch/launcher 修复；shutdown 调云存档取消/登录关闭/时长收尾），必须留在主类；状态属性也留在 `__init__`（v1 阶段不搬状态，见 §3.3）。

#### settings（2 个方法 / 72 行，保留 core）
`get_settings` :3428、`update_settings` :6441。被所有域读写、且是 RPC 契约面，留在 core 最省事。

#### installed / scan / 文件操作（12 + 3 个方法 / ≈679 行）
`_build_installed_summary` :7940、`_find_installed_record` :7969（**被 6 个域调用 30 次**）、`_installed_record_to_view` :8033、`list_installed_games` :8059、`launch_installed_game` :8084、`verify_installed_game` :8133、`installed_health_report` :8255、`repair_installed_game` :8268、`reinstall_installed_game(s)` :8330/:8352、`_find_scanned_executable` :9817、`scan_installed_games` :9873（268 行）、`open_installed_folder` :10141；依赖 `_snapshot_record_playtime`（playtime）、`start_install`（install）、`resolve_catalog_cover`（covers）等，宜与 tasks/playtime 同阶段（阶段 4）。

#### library prefs（7 个方法 / 90 行）
`get_library_prefs` :8418、`set_game_favorite` :8422、`set_game_hidden` :8434、`mark_game_played` :8446、`_recent_library_game_ids` :8453、`list_my_games` :8481；依赖 `_snapshot_record_playtime`（playtime）。阶段 4 与 playtime 一起拆。

#### profiles / 共享配置（31 个方法 / 952 行，含文件尾的 `rate_shared_game_profile` :17079–17130 与 `_shared_rating_average`/`_shared_profile_tags` :14310–14346）
profile CRUD/应用 8505–9005、安装期 profile override 9006–9052、共享配置 9053–9367；依赖 `game_profiles`/`profile_share_client`/`community_client`/`steam_shortcuts`；调用 playtime 的 `_derive_tianyi_launch_token`、community 的 `_community_request_context`。阶段 4。

#### community（20 个方法 / 442 行）
`:9368–9809`：`get_game_community` :9582、`react_game_community` :9629、`add_game_comment` :9667、`like_game_comment` :9708、`report_game_comment` :9742、`delete_game_comment` :9777、`_flush_community_pending` :9506；**出边 0**、入边 4（profiles 3、mods 1）；常量 `COMMUNITY_BANNED_MESSAGE` 被 `main.py` 引用 → 搬到新模块后由 `tianyi_service` re-export。阶段 1。

#### localimport / 本地导入（14 个方法 / 552 行）
`:12794–13345`：`_feature_bool`/`_feature_timestamp`/`_file_sha256`/`_feature_state_root`、`_save_vault_root`、`_download_queue_state_path`、`_default_backup_output_path`、`_normalize_backup_output_path`、`_normalize_scan_roots`、`scan_local_games` :12923、`import_local_games` :13022（224 行）、`_create_local_import_shortcut` :13246（100 行）。被 savevault/storage/playtime 复用 helper；`import_local_games` 调 installed/panel/install 的 `self` 方法。阶段 4。

#### savevault / 备份（15 个方法 / 698 行）
`:13346–14043`：`_flatten_save_source_paths`、`_build_save_vault_entries`、`_discover_save_source_paths`、`create_save_vault_snapshot` :13603、`list_save_vault` :13699、`delete_save_vault_snapshot` :13750、`build_save_vault_restore_plan` :13806、`export_backup` :13870、`inspect_backup` :13916、`build_backup_restore_plan` :13931、`restore_backup` :13961；**出边 28（全文件最高）**，依赖 cloudsave 路径 helper（10）、installed（2）、localimport（15）、panel（1）。阶段 4，且必须在云存档/localimport 之后。

#### mods（91 个方法 / 2,732 行）——首选第一刀
`:14347–17078`（注意 `rate_shared_game_profile` :17079–17130 属 profiles，不搬）：
懒加载与 mod 模块桥 14347–14441、根目录/AppID/路径 14442–14662、元数据读写 14663–15000、压缩包与来源 15001–15190、URL 下载安全 15191–15597、游戏状态与列表 15598–15738、安装/加载器/运维 15739–16641、Profile 导出导入 16647–17078。
**入边 0、出边 8**（installed 3、profiles 3、diagnostics 1、community 1），无需改 `__init__`、无新增状态（`_mod_url_download_guard_state` 为惰性属性 :15331-15335，随方法走）。测试覆盖 **1293 例**（12 个测试文件，见 §9/§10）。详见 §9。

---

## 3. 通用拆分与兼容策略

### 3.1 文件与类命名

- 一个域一个模块：`py_modules/<domain>_flow.py`，类名 `<Domain>FlowMixin`（沿用 `update_flow.py` / `UpdateFlowMixin` 的既有命名）；
- 纯函数/常量/异常 → `py_modules/service_common.py`（阶段 1A，无类）；
- 文件头 docstring 模板（与 `update_flow.py` 一致）：

```python
"""<域> 业务编排。

从 tianyi_service.TianyiService 拆出的第 N 块（P0 渐进拆分）：
- <职责 1>
- <职责 2>

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
也不 import 其它 *_flow 模块（跨域协作一律 self.xxx()）。
"""
```

### 3.2 依赖方向（硬规则）

```
service_common.py   ← 纯 stdlib / 无业务依赖
   ↑            ↑
所有 *_flow.py    只允许 import：stdlib、既有叶子模块（tianyi_store/tianyi_client/
                  steam_shortcuts/emulator_*/baidu_*/mod_* 等）、service_common
tianyi_service.py  import 各 *_flow 模块，class TianyiService(A, B, C, ..., UpdateFlowMixin)
```

- **禁止** `*_flow.py` 反向 `import tianyi_service`（会与主模块循环导入）；
- 允许 `mod_install_flow.py` 从 `mods_flow.py` 拿常量/helper（同域单向依赖，注意 `from X import NAME` 是**值拷贝**，被测试 patch 的常量必须定义在"实际使用它的模块"里）；
- 跨 mixin 协作一律 `self.xxx()`（MRO 解析，行为与现在同一个类完全一致）；禁止 `TianyiService.xxx(self)` 或 `super()` 硬编码。

### 3.3 状态归属（v1 阶段不搬状态）

- **`__init__` / 类级状态全部留在 `tianyi_service.py`**：mixins 只读写已有属性，**不新增/不删除 `__init__` 代码**。这样 `__init__` 137 行无需任何改动，状态初始化顺序零风险；
- 确需新状态时用惰性属性 + `getattr(self, "...", default)`（`UpdateFlowMixin._update_tls_insecure` 已是先例）；
- 类级常量（`:12789-12792`、`:16645`、MOD_* 常量块）随归属 mixin 搬运；访问仍走 `self.XXX` / 模块常量。

### 3.4 模块级符号兼容（re-export 面）

`service_common.py` 承接现 149–569 行的 helper/常量/异常后，`tianyi_service.py` 顶部保持显式 import（本文件仍用到的 + 为兼容而 re-export 的，后者加 `# noqa: F401` 或收进 `__all__`），确保以下 import 永远可用：

```python
# main.py:16 / tianyi_http.py:15 / tests 的既有 import 必须继续成立
from tianyi_service import (
    COMMUNITY_BANNED_MESSAGE, LocalWebNotReadyError, TianyiService,
    _redact_text, _describe_exception, _is_within_dir,
    PREFLIGHT_MIN_FREE_BYTES, BATCH_INSTALL_MAX_GAMES,
    POST_PROCESS_MAX_ATTEMPTS, CLOUD_SAVE_DATE_FORMAT, TianyiInstalledGame,
)
```

`TianyiInstalledGame` 目前由 `from tianyi_store import ...` 顺带 re-export，模块搬迁后即使主类不再使用也要保留该 import（加 noqa），否则 5 个测试文件会 ImportError。

### 3.5 测试 monkeypatch 目标迁移规则（最关键）

**规则**：方法体解析模块级名字用的是**方法所在模块的全局命名空间**。因此：

1. 被搬走的方法里引用到的模块级函数/常量，若测试原本 patch `tianyi_service.<name>`，则 patch 目标同步改为**新模块**（`<domain>_flow.<name>`）；
2. 仍留在 `tianyi_service.py` 的方法，其 patch 目标不变；
3. 被 patch 的**模块对象**（`svc_module.tempfile`、`svc_module.aiohttp`、`svc_module.subprocess`、`svc_module.os`、`svc_module.shutil`、`svc_module.emulator_health`、`svc_module.profile_share_client`）是同一份 Python 模块对象，**无需迁移**；
4. `monkeypatch.setattr(service, "_method", fake)`（实例属性）无需迁移；
5. 已定义的迁移清单（本方案已逐行核对）：
   - mods：11 行（`_launch_external` 5、`MOD_ZIP_*`/`MOD_URL_*` 5、`MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS` 读 1），见 §9.6；
   - diagnostics：2 行（`_find_steam_root`、`_tail_text`）；
   - community：1 行（`_community_get_device_id`）；
   - login：9 行（`refresh_baidu_oauth_token`、`resolve_baidu_openapi_share_url`、`exchange_baidu_oauth_code`、`fetch_baidu_openapi_user_info`、`resolve_baidu_share`、`request_qr`、`fetch_qr_image`、`poll_qr`、`complete_login`）；
   - install / profiles / installed：约 20–30 行（`add_or_update_tianyi_shortcut`、`resolve_tianyi_shortcut_sync`、`update_tianyi_shortcut_launch`、`ensure_emulator`、`create_launch_wrapper`、`fetch_access_token`、`fetch_download_url`、`probe_resume_support`、`resolve_share`、`find_rom_file`、`setup_emulator`、`emulator_status`、`_launch_external` 等），按附录 B 命令逐 PR 扫描；
   - cloudsave：1 行（`tianyi_service.collect_emulator_save_paths`）；
   - playtime / covers：0。
6. 每个拆分 PR 的提交说明里附 "patch 目标迁移清单"，review 时对照 `tests/` 的 diff 审查。

### 3.6 类限定引用 / staticmethod / classmethod / isinstance

- 现有 8 处 `TianyiService._xxx(...)` 类限定引用必须改为"归属 mixin 类"或 `self._xxx(...)`：
  `:9124/:9127`（profiles，`_shared_rating_average`/`_shared_profile_tags`）、`:13017`（localimport，`_normalize_local_import_item`）、`:13718`（savevault，`_save_vault_snapshot_view`）、`:14611`（mods，`isinstance(self, TianyiService)`）、`:15384/:16748/:16750`（mods，`TianyiService._mod_url_header` 等）。
  改法：`isinstance(self, TianyiService)` → `isinstance(self, ModsFlowMixin)`（`TianyiService` 继承它，语义等价；测试里 `TianyiService._mod_game_appid(plain_record, ...)` 的无绑定调用仍会因为 MRO 解析成功而保持行为）；类限定调用改成 `self.` 或所属 mixin 类名。
- `@staticmethod` / `@classmethod` 装饰器原样搬运；`classmethod` 内 `cls._xxx()` 在同一 mixin 内成立；
- 搬迁前用附录 B 的 `TianyiService\.` / `isinstance(self, TianyiService)` 命令确认新文件为 0。

### 3.7 MRO 与命名冲突

- 460 个方法名目前**无重名**（同一类内定义），拆成多个 mixin 后不会覆盖；PR 前用脚本确认新类之间无同名方法；
- 基类顺序：`class TianyiService(InstallFlowMixin, InstallPostFlowMixin, CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin, LoginFlowMixin, LoginCaptureFlowMixin, PanelFlowMixin, CatalogFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, DiagnosticsFlowMixin, CommunityFlowMixin, TasksFlowMixin, InstalledFlowMixin, PlaytimeFlowMixin, ProfilesFlowMixin, SaveVaultFlowMixin, LocalImportFlowMixin, LibraryFlowMixin, UpdateFlowMixin)`；
- 顺序原则上不影响行为（无同名方法），为降低 diff 噪音建议**按拆分阶段追加到末尾**，`UpdateFlowMixin` 保持在末尾。

### 3.8 文档 / 版本 / 回滚

- 每个 PR 同步更新：`docs/ARCHITECTURE.md` + `ARCHITECTURE.en.md`（目录地图、服务分层图、`tianyi_service.py:行号` 引用——建议改为"方法名"锚点）、`docs/DEVELOPMENT.md` + `.en.md`（测试清单）、`CHANGELOG.md`；
- 版本按仓库惯例每阶段一个 patch release（0.37.2、0.37.3…；如果一次发 0.38.0 也可，CHANGELOG 分段即可）；**动手前先把本地 v0.37.0/v0.37.1 tag 推到远端**作为可回滚基线（当前未推送）；
- 回滚：每个阶段 = 一个独立 commit/PR，纯代码搬迁、无数据迁移、无状态格式变化 → `git revert <commit>` 即回到上一版；不需要 feature flag / 兼容开关。回滚后仅需清 `__pycache__` 并重启插件。

---

## 4. 阶段 0：护栏（ruff / mypy / 测试快照）

**目标**：在搬任何代码之前，先让"方法丢失 / 契约被破坏"可被 CI 立即抓到。**不改业务代码。**

> 现状：护栏任务（并行）已在工作树落地 `pyproject.toml`（ruff `E9,F63,F7,F82`；mypy 只查 `py_modules/task_center.py`）与 `requirements-dev.txt` 的 `ruff>=0.6,<1` / `mypy>=1.10,<2`。本阶段以"补齐 + 对齐"为主。

### 4.1 交付物

| 文件 | 改动 | 说明 |
| --- | --- | --- |
| `pyproject.toml` | 补齐 `[tool.ruff]`/`[tool.mypy]`（若并行任务未覆盖） | 高置信规则起步，禁止为了绿而放宽版本上界 |
| `requirements-dev.txt` | 已有 ruff/mypy 依赖（并行任务） | 与 CI 一致 |
| `Makefile` | 新增 `lint` 目标（`ruff check .` + `python -m mypy`） | 与 CI 命令一致（对齐 ROADMAP §2） |
| `.github/workflows/ci.yml` | python job 增加 lint 步骤（pytest 之前） | 失败即红，不阻塞现有 pytest 语义 |
| `tests/test_service_contract.py`（**新增**） | 服务契约快照 + 行数棘轮 | 见 §4.2 |
| `docs/DEVELOPMENT.md` / `.en.md` | 提交前检查清单加 ruff/mypy/契约测试命令 | 对齐 ROADMAP §2 |

### 4.2 `tests/test_service_contract.py` 设计

```python
# 文件内容要点（本阶段新增，之后每个拆分 PR 都靠它兜底）
1. SERVICE_METHOD_SNAPSHOT：当前 460 个 TianyiService 方法名的冻结集合（一次性从 AST 生成并提交）。
   test_all_methods_still_exist():      set(dir(TianyiService)) ⊇ snapshot，差集为空；
   test_method_names_are_public_rpc_ok(): 抽查 main.py 125 个调用名、tianyi_http.py 50 个调用名均可解析。
2. MODULE_IMPORT_CONTRACT：assert 可 from tianyi_service import COMMUNITY_BANNED_MESSAGE,
   LocalWebNotReadyError, TianyiService, _redact_text, _describe_exception, _is_within_dir,
   PREFLIGHT_MIN_FREE_BYTES, BATCH_INSTALL_MAX_GAMES, POST_PROCESS_MAX_ATTEMPTS,
   CLOUD_SAVE_DATE_FORMAT, TianyiInstalledGame。
3. MIXIN_CONTRACT：issubclass(TianyiService, UpdateFlowMixin)；之后每拆一个 mixin 追加一行断言。
4. LINE_BUDGET_RATCHET：assert 主文件行数 <= 当前预算（阶段 0 写 17130；每阶段 PR 手动下调到 §5-§8 预算），
   防止拆分期间继续往主文件堆代码；同时 assert 每个 *_flow.py / service_common.py <= 1500 行。
5. NO_REVERSE_IMPORT：读取每个新模块源码，assert "import tianyi_service" 不在其中（阶段 1 起生效）。
```

### 4.3 静态检查渐进策略

- **ruff**：首版沿用 `E9,F63,F7,F82`（零误报）。每拆出一个新模块，在 CI 的 lint 步骤对该模块单独追加 `F401,F811,F821,F841`（新代码按严规则写，存量 `tianyi_service.py` 用 per-file-ignore 豁免）；待主文件缩到 <1500 行后再全局开启 F 规则。
- **mypy**：白名单式渐进。`files = ["py_modules/task_center.py", "py_modules/service_common.py", <本阶段新增 *_flow.py>]`，配置 `ignore_missing_imports=true`、`disallow_untyped_defs=false`、`check_untyped_defs=true`；新模块从第一天起零 mypy error。`tianyi_service.py` 暂不查（460 个无标注方法，全查只会淹没信号），等主文件缩小后再纳入。
- 命令（本地与 CI 一致）：

```powershell
# 全量测试（PowerShell，workdir = 仓库根）
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m pytest -q
# 期望：2894 passed（或 ≥2894，含本阶段新增契约测试）

# 静态检查（.venv 内 ruff/mypy 或 CI 同款）
ruff check .
python -m mypy
python -m compileall -q main.py py_modules tests
```

### 4.4 验收

- 阶段 0 落地时**业务代码 0 diff**（`git diff --stat` 只含配置/测试/文档）；
- `pytest -q` 全绿（≥2894）；`ruff check .`、`mypy`、`compileall` 全绿；
- 契约测试可在"人为删掉一个方法"时变红（人工验证一次后还原）；
- 风险与回滚：几乎为 0；若 lint 基线噪音大，缩小 select 而不是加 ignore 散弹；回滚 = revert 该 PR，不影响业务。

---

## 5. 阶段 1：公共底座 + 3 个最低耦合 mixin

**阶段目标**：tianyi_service.py 从 17,130 行降到 **≈12,880 行**；验证 mixin 机制与契约测试；不碰安装/云存档/登录。

**进展（v0.43.0）**：1B + 1D + 1C + 2A + 2B + 3A 已落地，主文件 17,130 → 7,232 行；阶段 2 的 ≤8,000 行目标已达成，继续按 login/panel/covers 收敛。

### 5.1（1A）`py_modules/service_common.py` —— 纯函数/常量/异常底座

- **搬运**（方法名列表 = 精确清单）：
  - helper 20 个：`_describe_exception` :149、`_now_wall_ts` :314、`_is_tianyi_share_url` :322、`_is_baidu_share_url` :341、`_share_provider` :352、`_dir_size_bytes` :368、`_is_within_dir` :386、`_safe_int` :404、`_format_size_bytes` :412、`_format_playtime_seconds` :426、`_format_hours_value` :438、`_disk_free_bytes` :452、`_task_to_view` :462、`_is_terminal` :487、`_runtime_arch_name` :501、`_tail_text` :511、`_write_private_file` :526、`_redact_text` :536、`_parse_version` :545、`_launch_external` :551；
  - 83 个模块级常量（156–312 为主，含 `_TIANYI_SHARE_HOSTS`/`_BAIDU_SHARE_HOSTS`/`_REDACT_PATTERN`）；
  - 3 个异常类：`ArchiveRepairScheduled` :360、`InstallRetryable` :364、`LocalWebNotReadyError` :492。
- **导入**：仅 stdlib（`os`/`re`/`shutil`/`platform`/`subprocess`/`time`/`typing`/`urllib.parse`）；不 import 任何 `py_modules` 模块。
- **兼容策略**：`tianyi_service.py` 顶部 `from service_common import (...)`（仍用到的 + §3.4 re-export 面）；**此时方法仍全在 `tianyi_service.py`，它们解析的是本模块全局名，测试 patch `tianyi_service._tail_text`/`_launch_external` 继续生效 → 测试零改动**。
- **目标文件大小**：≈450 行。
- **测试**：`pytest -q` 全量（应零 diff 全绿）+ `tests/test_service_contract.py`（补 `service_common` 导入断言）。
- **风险**：极低（纯函数搬迁）。唯一坑：`_launch_external` 用 `subprocess.Popen`、`_write_private_file` 用 `os.chmod(0600)`，行为不得变；`_tail_text` 的 encoding/errors 参数保持。
- **回滚**：revert 单 commit。

### 5.2（1B）Mods 域（首选第一刀，详细规格见 §9）

- **目标文件**：`mods_flow.py`（`ModsFlowMixin`，57 方法/1392 行）、`mod_install_flow.py`（`ModInstallFlowMixin`，24 方法/908 行）、`mod_profile_flow.py`（`ModProfileFlowMixin`，10 方法/432 行 + 类常量 `MOD_PROFILE_FILE_MAX_BYTES`）。
- **搬运**：`:14347–17078` 共 91 个方法 + MOD_* 15 个常量（:233–269）+ 类常量 :16645；**不搬** `rate_shared_game_profile` :17079–17130（属 profiles 域）。
- **导入**：stdlib（asyncio/hashlib/importlib/ipaddress/json/os/re/shutil/subprocess/tempfile/time/urllib.parse）、`aiohttp`、`archive_bundle.looks_like_multi_volume_name`、`community_client`、`config`、`profile_share_client`、`tianyi_store.TianyiInstalledGame`、`service_common._safe_int/_launch_external`；`importlib.import_module("mod_*")` 懒加载链保持不变。
- **兼容改动**：4 处 `TianyiService.` 引用（§3.6）；`isinstance(self, TianyiService)` → `isinstance(self, ModsFlowMixin)`；MOD 常量按使用模块归属（`MOD_EXECUTABLE_WARNING` 归 `mod_install_flow.py`，其余归 `mods_flow.py`）；测试 patch 目标迁移 11 行（§9.6）。
- **测试**：§10 阶段 1B 列出的 12 个 mod 测试文件（1293 例）+ 全量。
- **验收**：`tianyi_service.py` ≈13,940 行；三个新文件均 <1500 行。
- **风险/回滚**：低（入边 0）；主要风险是 patch 目标迁移与 4 处类限定引用。回滚 = revert（单 PR 3 个逻辑 commit）。

### 5.3（1C）Diagnostics + Storage（16 方法 / 617 行）

> ✅ **已完成（v0.40.0）**：16 个方法迁到 `diagnostics_flow.py`（660 行）；5 个 helper 下沉 `service_common.py`；主文件 13,866 → 13,226 行；`tests/test_diagnostics.py` 2 处 patch 目标迁移；契约测试见 `tests/test_diagnostics_flow_mixin.py`。以下保留原始规划作历史参考。

- **目标文件**：`diagnostics_flow.py`（`DiagnosticsFlowMixin`）。
- **搬运**：诊断 6 个（10152–10582）+ 存储清理 3 个（8382–8414）+ 存储选项 1 个（9810–9816）+ 下载队列统计 4 个（14044–14122）+ 模拟器健康 2 个（14123–14189）；依赖 `service_common` 的 helper/常量（`PREFLIGHT_MIN_FREE_BYTES` 因 install 也用，保留在 `service_common`）；`_plugin_version` 随本 mixin（`update_flow.py` 靠 `self._plugin_version()` 反向调用）。
- **导入**：`io`/`json`/`os`/`platform`/`re`/`shutil`/`time`/`zipfile`/`aiohttp`/`config`/`decky`、`dataclasses.asdict`、`storage_options.detect_storage_options`、`emulator_manager.*`、`steam_shortcuts.*`、`tianyi_client.build_tls_context`、`baidu_qr.request_qr`、`storage_cleanup.*`、`download_queue`、`emulator_health`、`service_common` 的 5 个 helper。
- **兼容**：`test_diagnostics.py:27-28` patch 目标迁到 `diagnostics_flow`（2 行）；`_read_download_queue_snapshot` 对 localimport 的 `_download_queue_state_path`/`_feature_bool` 用 `self.`（阶段 4 前仍解析到主类，合法）。
- **测试**：`test_diagnostics.py`(7) `test_storage_options.py`(10) `test_storage_cleanup.py`(4) `test_download_queue.py`(78) `test_emulator_health.py`(86) `test_log_path.py`(24) `test_update_flow.py`(3) `test_plugin_import.py`(2) + 全量。
- **验收**：主文件 ≈13,320 行。风险：低（出边 2、入边 1）。

### 5.4（1D）Community（20 方法 / 442 行）

> ✅ **已完成（v0.39.0）**：20 个方法全部迁出，`community_flow.py` 482 行（20 方法 / 442 行）；`COMMUNITY_BANNED_MESSAGE` 随迁并由 `tianyi_service` re-export（`main.py` 契约不变）；`_is_within_dir` 下沉 `service_common`；`tests/test_shared_profiles.py` 1 处 monkeypatch 目标迁移；契约测试 `tests/test_community_flow_mixin.py`（9 例）与 `tests/test_service_contract.py`（48 例）；主文件 14,340 → 13,866 行。以下保留原始规划与行号作历史参考。

- **目标文件**：`community_flow.py`（`CommunityFlowMixin`）。
- **搬运**：`:9368–9809` 全部 20 个方法；`COMMUNITY_BANNED_MESSAGE` 挪到本模块，`tianyi_service.py` re-export（`main.py:16` 契约）。
- **导入**：`asyncio`/`os`/`typing`、`config`、`community_client`、`game_community.*`（10 个别名函数）、`tianyi_store.clean_community_nickname`、`service_common` 若干。
- **兼容**：`test_shared_profiles.py:711` patch `_community_get_device_id` → `community_flow`（1 行）。
- **测试**：`test_community_client.py`(16) `test_community_governance.py`(41) `test_game_community.py`(8) `test_shared_profiles.py`(38) `test_feature_integration.py`(21) + 全量。
- **验收**：主文件 ≈12,880 行；风险低（出边 0、入边 4）。

### 5.5 阶段 1 验收

> **进展（v0.43.0）**：1B/1D/1C/2A/2B/3A 已合入；阶段 1 ≤13,000 与阶段 2 ≤8,000 行目标均已达成（当前 7,232 行）。

- 4 个 PR（1A~1D）逐个合入，每 PR 后全量绿；阶段末主文件 **≤13,000 行**；
- `git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py` 为空；
- 新增 `tests/test_service_contract.py`、`tests/test_mods_flow_mixin.py` 等契约测试全绿；
- `ruff check` / `mypy` 白名单（`service_common` + 5 个新模块）零错误。

---

## 6. 阶段 2：安装/卸载 + 云存档（最大、最需要顺序）

**阶段目标**：主文件 ≈7,800 行。前置：阶段 1A 的 `service_common.py` 已就位（安装/云存档需要 10+ 个 helper，不要复制）。

### 6.1（2A）安装 / 卸载：`install_flow.py` + `install_post_flow.py`

> ✅ **已完成（v0.41.0）**：53 个方法迁出（`install_flow.py` 1,085 行 / 27 方法，`install_post_flow.py` 1,132 行 / 26 方法）；主文件 13,226 → 11,103 行；32 处 patch 目标迁移；契约测试 `tests/test_install_flow_mixin.py`。

- **`install_flow.py`（`InstallFlowMixin`，27 方法 / ≈956 行）**：卸载 6221–6440（5）、安装入口/计划/建任务 6502–7039（9，含 `_build_install_plan` 220 行与 `_create_tasks_from_plan` 110 行）、分组恢复 7107–7250（9）、后处理调度 `_schedule_post_process_task`/`_run_post_process_task` 7555–7608（2）、预检 `_preflight_probe_path`/`preflight_install` 8187–8254（2）。
- **`install_post_flow.py`（`InstallPostFlowMixin`，26 方法 / ≈1,070 行）**：10583–11652：`_install_lock_for`、`_resolve_install_root`、`_post_process_completed_task`（129 行）、`_install_payload`、`_finalize_group_install`、Steam/模拟器快捷方式注册、exe 查找、解压/合并 staging。
- **导入**：`tianyi_client.*`、`baidu_client.*`、`baidu_openapi_client.*`、`emulator_manager.*`、`emulator_setup.setup_emulator`、`seven_zip_manager`、`steam_shortcuts.*`、`archive_bundle.build_bundle_index/looks_like_multi_volume_name`、`service_common`（`_disk_free_bytes/_format_size_bytes/_is_within_dir/_is_terminal/_share_provider/_describe_exception/_now_wall_ts/_redact_text/_safe_int/_task_to_view`）、异常 `ArchiveRepairScheduled/InstallRetryable`。
- **兼容**：类限定引用 0；测试 patch 目标迁移约 15–20 行（`add_or_update_tianyi_shortcut`、`resolve_tianyi_shortcut_sync`、`fetch_access_token`、`fetch_download_url`、`probe_resume_support`、`resolve_share`、`_launch_external` 等，见附录 B 扫描）；`self._maybe_schedule_group_post_process()` 等被 `refresh_tasks`（仍在本类/阶段 4 的 tasks mixin）调用 → `self.` 解析不受影响。
- **测试**：`test_install_pipeline.py`(31) `test_install_reliability.py`(22) `test_batch_install.py`(7) `test_resume_probe.py`(10) `test_reinstall.py`(4) `test_backend_fixes.py`(23) `test_emulator.py`(73) `test_executable_name.py`(2) `test_steam_shortcut_flow.py`(6) `test_update_install.py`(4) `tests/sim/test_install_sim.py`(5) `tests/sim/test_restart_sim.py`(7) `tests/sim/test_aria2_fault_sim.py`(8) + 全量。
- **风险**：中。安装链路是用户最长路径（下载→解压→注册 Steam），但本阶段纯搬迁；特别注意 `_post_process_completed_task` 内对 `self._quarantine_download_file()`（tasks 域，阶段 4 前仍在主类）与 `self._invalidate_panel_cache()`（阶段 3）的 `self` 调用合法。
- **回滚**：revert（2 个逻辑 commit：入口/计划/卸载、后处理/解压/注册）。

### 6.2（2B）云存档：拆 3 个文件

> ✅ **已完成（v0.42.0）**：`cloud_save_flow.py` 722 行 / 16 方法、`cloud_save_restore_flow.py` 996 行 / 13 方法、`cloud_path_flow.py` 1,195 行 / 26 方法；主文件 11,103 → 8,347 行；云存档测试 4 处 patch 目标迁移；契约测试 `tests/test_cloud_save_flow_mixin.py`。

- **`cloud_save_flow.py`（`CloudSaveFlowMixin`，20 方法 / ≈690 行）**：上传状态机 3439–3553、RPC 状态/启动 3691–3750、退出自动上传/gamewatch/指纹/打包/任务主体 5710–6220。
- **`cloud_save_restore_flow.py`（`CloudSaveRestoreFlowMixin`，17 方法 / ≈960 行）**：恢复状态机 3554–3690、恢复选项/列表 3751–3974、模拟器恢复计划 3975–4080、`plan_cloud_save_restore` 4081–4343、`apply_cloud_save_restore` 4344–4570。
- **`cloud_path_flow.py`（`CloudPathFlowMixin`，18 方法 / ≈1,140 行）**：路径规范化/去重/Proton 前缀/版本时间/manifest 解析/候选发现/下载解压/恢复目标/copy plan 4571–5709。
- **导入**：`save_manifest.*`、`emulator_saves.*`、`tianyi_client.download_cloud_archive/upload_archive_to_cloud/list_cloud_archives`、`seven_zip_manager.SevenZipError`、`gamewatch.GameWatcher`（keep in `__init__`）、`service_common`（`_is_within_dir/_now_wall_ts/_safe_int`）、`CLOUD_SAVE_*` 常量。
- **兼容**：savevault（阶段 4）复用 `cloud_path_flow` 的 helper → `self.` 跨 mixin 调用；cloudsave 测试几乎全用实例级 patch/`config` patch → **模块级 patch 仅 1 行**（`tianyi_service.collect_emulator_save_paths` → `cloud_path_flow`）。
- **测试**：`test_cloud_auto.py`(9) `test_cloud_save_version.py`(22) `test_emulator_saves.py`(34) `tests/sim/test_cloud_save_sim.py`(9) `tests/sim/test_restore_sim.py`(2) `test_backend_fixes.py`(23) `test_feature_integration.py`(21) + 全量。
- **风险**：中偏高（恢复 plan/apply 会写文件，但拆分不改逻辑；ROADMAP §3 的恢复测试缺口是既有风险，不是拆分引入）。**严禁**在本 PR 顺手修 bug。
- **回滚**：revert（3 个逻辑 commit）。

### 6.3 阶段 2 验收

- 主文件 **≤8,000 行**；`install_*` / `cloud_*` 每文件 <1500 行；
- 全量 2894 绿 + 两个新契约测试文件；
- 手工冒烟（Linux/SteamOS 或 mock）：一次完整安装（单包/分卷）、一次云存档上传、一次恢复 plan（不 apply）、一次失败任务重试。

---

## 7. 阶段 3：登录 + 面板 + 封面目录

**阶段目标**：主文件 ≈4,400 行。

### 7.1（3A）登录：`login_flow.py` + `login_capture_flow.py`

- **`login_flow.py`（`LoginFlowMixin`，33 方法 / ≈920 行）**：1080–1522（登录 URL/状态/百度网页扫码/OpenAPI/手动 Cookie/clear）与 1922–2398（天翼扫码 `start_qr_login`/`poll_qr_login`/`stop_qr_login`/`get_qr_login_image`/采集启停）。
- **`login_capture_flow.py`（`LoginCaptureFlowMixin`，29 方法 / ≈1,140 行）**：11653–12793（扫码上下文/SSL/header/CookieJar 引导/采集状态机/CDP/Cookie DB/本地 Web 探活）。
- **导入**：`baidu_qr.*`、`baidu_client.*`、`baidu_openapi_client.*`、`tianyi_client.get_user_account`、`ssl/sqlite3/base64`、`service_common.LocalWebNotReadyError/_launch_external` 等。
- **兼容**：`LocalWebNotReadyError` 由 `service_common` 定义、`tianyi_service` re-export（`main.py:16`/`tianyi_http.py:15` 契约）；9 处 baidu patch 目标迁移（§3.5）；`clear_login` 调云存档的 `_cancel_cloud_save_task`/`_set_cloud_save_state` → `self.`（阶段 2 后已在 mixin）。
- **测试**：`test_baidu_integration.py`(8) `test_baidu_qr.py`(21) `test_baidu_client.py`(1) `test_baidu_openapi_client.py`(5) `test_baidu_health.py`(1) `test_tls_bundle.py`(2) `test_service_safety.py`(22) + 全量。
- **风险**：中（状态机多、内部函数多）；`_ensure_local_web_ready`/`_peek_local_web_url`/`_probe_local_route` 属天翼登录页探活，与本域一起搬（出边 3，自洽）。

### 7.2（3B）面板：`panel_flow.py`

- **目标**：`PanelFlowMixin`，7 方法 / ≈206 行（874–1079）。
- **导入**：`asyncio`/`time`/`dataclasses.asdict`、`config`、`task_center`、`service_common._describe_exception/_is_terminal/_task_to_view`；`PANEL_*` 常量从 `service_common` 取用。
- **兼容**：`_invalidate_panel_cache`/`_count_active_tasks` 有 33 处入边——搬迁后全部 `self.` 继承解析，行为不变；`get_panel_state` 依赖 `_build_installed_summary`（installed，阶段 4 前在主类）、`refresh_tasks`（tasks）、`get_login_capture_status`（login，阶段 3A 后为 mixin）、`_baidu_openapi_payload`（login）、`get_cover_proxy_base`（covers）——全部 `self.` 调用合法。
- **测试**：`test_task_center.py`(115) `test_task_center_service.py`(26) `test_backend_fixes.py`(23) + 全量。
- **风险**：中（全文件入边最高，但只是"被调方身份"变化；缓存状态仍在 `__init__`）。放本阶段最后；回滚 = revert。

### 7.3（3C）封面/目录：`catalog_flow.py`

- **目标**：`CatalogFlowMixin`，30 方法 + `_auto_update_catalog` / ≈1,045 行（2398–3427、712–726）。
- **导入**：`game_catalog`、`catalog_signature`、`aiohttp`、`csv/io/json/hashlib/platform/tempfile`、`library_prefs.get_library_prefs`、`emulator_manager.available_platforms`、`tianyi_client.build_tls_context`、`service_common._format_hours_value/_format_size_bytes/_now_wall_ts/_redact_text/_safe_int`、`CATALOG_*`/`HLTB_*`/`PROTONDB_*` 常量。
- **兼容**：`_build_qr_ssl_context`（login capture）跨 mixin `self.`；`list_catalog` 调 `_library_prefs_path`（library，阶段 4 前在主类）`self.` 合法；**测试模块级 patch 0 行**，仅 `test_catalog_update.py` 的实例 patch 不受影响。
- **测试**：`test_game_catalog.py`(50) `test_catalog_platform.py`(12) `test_catalog_update.py`(6) `test_json_catalog.py`(9) `test_catalog_providers.py`(3) `test_export_remote_catalog.py`(4) `test_cover_proxy.py`(3) `test_builtin_catalog.py`(1) `test_committed_catalog_json.py`(3) `test_catalog_signature.py`(1) + 全量。
- **风险**：低（测试 patch 面 0）。回滚 = revert。

### 7.4 阶段 3 验收

- 主文件 **≤4,700 行**；本阶段新增 4 个文件均 <1500 行；
- 全量绿 + 登录/面板/目录契约测试；
- 冒烟：天翼扫码登录、百度扫码登录、OpenAPI 授权、面板首屏、目录刷新、封面代理。

---

## 8. 阶段 4（收尾，4 阶段主计划之外，但 <1500 行达标必需）

> 阶段 0~3 完成后主文件仍 ≈4,437 行，**必须**继续拆剩余 3,966 行；阶段 4 完成后 ≈470 行。

| 子步 | 目标文件（类） | 搬运方法 / 行数 | 关键点 |
| --- | --- | --- | --- |
| 4A | `tasks_flow.py`（`TasksFlowMixin`） | 18 方法 / ≈476 行（7040–7096、7251–7939；7555–7608 已随 install 拆走） | 出边 35，但此时 install 已拆，`self._maybe_schedule_group_post_process()` 等解析到 install mixin；`refresh_tasks` 是面板/维护主循环入口 |
| 4B | `installed_flow.py`（`InstalledFlowMixin`） | 12+3 方法 / ≈679 行（7969–8414 去掉已搬的存储清理/预检、9817–10151） | `_find_installed_record` 是 6 域 30 次调用的公共入口 → 放 4B 前先确认 `self._snapshot_record_playtime`（4C）等仍可解析（同阶段内完成即可） |
| 4C | `playtime_flow.py`（`PlaytimeFlowMixin`） | 10 方法 / 519 行（1523–1921、14190–14309） | 测试零 patch；`_resolve_installed_record_by_app_id` 与 installed 联动，建议 4B/4C 同 PR 或紧邻 |
| 4D | `profiles_flow.py`（`ProfilesFlowMixin`） | 31 方法 / ≈952 行（8505–9367、14310–14346、17079–17130） | 含文件尾的 `rate_shared_game_profile`；`TianyiService._shared_rating_average` 等 2 处类限定引用改 `self.`；patch 迁移 ~10 行 |
| 4E | `save_vault_flow.py`（`SaveVaultFlowMixin`） | 15 方法 / 698 行（13346–14043） | 出边 28（全文件最高），依赖 cloud path/localimport helper（此时已是 mixin）→ 必须最后拆 |
| 4F | `local_import_flow.py`（`LocalImportFlowMixin`） | 14 方法 / 552 行（12794–13345） | 含 `_feature_*`/`_save_vault_root`/`_download_queue_state_path` 等被 savevault/storage/playtime 复用的 helper；建议排在 4D/4E 之前或同期 |
| 4G | `library_flow.py`（`LibraryFlowMixin`） | 7 方法 / 90 行（8415–8504） | 依赖 `_snapshot_record_playtime`（4C）；与 4C 同 PR 最省事 |
| — | `tianyi_service.py` 最终保留 | `__init__` :575–711、`initialize`、`shutdown`、`maintenance_tick`、`get_settings`/`update_settings`、各 mixin import、re-export 面、class 声明 | ≈470 行；生命周期编排保持集中，不再有业务实现 |

- **顺序建议**：4A → 4F → 4B → 4C+4G（同 PR）→ 4D → 4E；每步独立 PR + 全量测试。
- **风险**：4E/4A 出边大，但都是 `self.` 调用，且此前阶段已消除"被调方在巨型类里"的耦合；4D 需要处理 2 处类限定引用。
- **验收**：主文件 <1500（实测预期 ≈470），全部新文件 <1500，2894+ 全绿。

---

## 9. 首选提取建议：Mods 域（阶段 1B）

> ✅ **已完成（v0.38.0）**：91 个方法全部迁出，`mods_flow.py` 1,443 行 / 57 方法、`mod_install_flow.py` 935 行 / 24 方法、`mod_profile_flow.py` 463 行 / 10 方法；`service_common.py` 承接 `_safe_int`/`_launch_external`；契约测试见 `tests/test_mods_flow_mixin.py`。以下保留原始规划与行号作历史参考。

### 9.1 为什么是它（三个客观理由）

1. **入边 = 0**：全文件唯一一个"没有任何其它域方法调用它"的大域（AST 实测）。其它大域入边：install 32、panel 33、installed 30、cloudsave 23、profiles 17、covers 13、login 13。入边 0 = 搬迁后不需要动任何调用方，MRO 继承天然保持契约。
2. **价值最高**：91 个方法 / 2,732 行 = 主文件的 **15.9%**，一次 PR 即可让主文件从 17,130 → ≈14,360 行（配阶段 1A 后 ≈13,940）。
3. **测试安全网最厚**：直接相关测试 **1,293 例**（占全套 47.6%）：`test_mod_source.py`(321)、`test_mod_loader.py`(153)、`test_mod_archive.py`(135)、`test_mod_game_state.py`(129)、`test_mod_profile_io.py`(117)、`test_mod_metadata.py`(90)、`test_mod_manager.py`(90)、`test_mod_advanced_integration.py`(66)、`test_mod_source_integration.py`(61)、`test_loader_lifecycle_integration.py`(51)、`test_mod_manager_integration.py`(47)、`test_mod_profile_io_integration.py`(33)。
4. 附带优势：mods 方法本身已大量委托给 `mod_manager.py`/`mod_archive.py`/`mod_metadata.py`/`mod_source.py`/`mod_loader.py`/`mod_game_state.py`/`mod_profile_io.py`（懒加载 `importlib.import_module`），mixin 只负责编排 → 搬迁后模块边界天然清晰；`__init__` 无需任何改动（无新状态，`_mod_url_download_guard_state` 是惰性属性）。

### 9.2 精确方法清单（91 个，拆 3 个文件）

> 行区间含方法间空行；`:14347–17078` 之外一律不搬（尤其 `rate_shared_game_profile` :17079–17130 属 profiles）。

**`mods_flow.py` / `ModsFlowMixin`（57 个方法，1392 行）**

| 子块 | 行区间 | 方法 |
| --- | --- | --- |
| 懒加载/模块桥 | :14347–14441 | `_lazy_mod_module`, `_mod_manager_module`, `_mod_archive_module`, `_mod_metadata_module`, `_mod_source_module`, `_mod_loader_module`, `_mod_game_state_module`, `_mod_profile_io_module`, `_call_mod_core`, `_mod_manager_call`, `_mod_result` |
| 根目录/AppID/路径 | :14442–14662 | `_mods_root`, `_require_installed_game_root`, `_mod_priority`, `_mod_bool`, `_mod_path_component`, `_require_installed_game_record`, `_mod_steam_libraries`, `_mod_appid_has_manifest`, `_mod_game_appid_with_source`, `_mod_game_appid`, `_mod_game_dir`, `_game_mod_metadata_dir` |
| 元数据读写 | :14663–15000 | `_write_game_mod_metadata`, `_read_game_mod_metadata`, `_remove_game_mod_metadata`, `_game_mod_files_metadata`, `_game_mod_metadata_map`, `_mod_metadata_scalar`, `_sanitize_mod_metadata`, `_sanitize_mod_source`, `_merge_game_mod_metadata` |
| 压缩包/来源 | :15001–15190 | `_mod_archive_runner`, `_mod_archive_value_error`, `_extract_mod_archive_source`, `_mod_source_name_hint`, `_prepare_mod_source`, `_prepare_loader_source`, `_read_mod_source_metadata` |
| URL 下载安全 | :15191–15597 | `_parse_mod_source_url`, `_resolve_mod_download_url`, `_mod_source_sidecar`, `_mod_url_host_is_local`, `_validate_mod_download_url`, `_mod_url_download_guard`, `_mod_url_header`, `_mod_size_label`, `_mod_url_download_filename`, `_mod_url_archive_suffix`, `_stream_mod_download`, `_download_mod_archive`, `_mod_metadata_autofill` |
| 游戏状态/列表 | :15598–15738 | `_game_mod_state_root`, `_read_game_mod_game_state`, `_record_game_mod_game_state`, `_analyze_game_mod_dependencies`, `list_game_mods` |

**`mod_install_flow.py` / `ModInstallFlowMixin`（24 个方法，908 行）**

| 子块 | 行区间 | 方法 |
| --- | --- | --- |
| 安装 Mod | :15739–16034 | `_install_game_mod_from_source_dir`, `install_game_mod`, `install_game_mod_from_url` |
| 加载器 | :16035–16422 | `get_game_mod_loader`, `install_game_mod_loader`, `_resolve_game_loader_kind`, `_game_native_mod_display_path`, `list_game_mod_loader_backups`, `restore_game_mod_loader_backup`, `scan_game_native_mods`, `set_game_native_mod_enabled`, `uninstall_game_mod_loader`, `open_game_loader_folder` |
| 运维 | :16423–16646 | `get_game_mod_dependencies`, `check_game_mod_game_updates`, `open_game_mod_folder`, `set_game_mod_enabled`, `set_game_mod_priority`, `uninstall_game_mod`, `restore_vanilla_game_mods`, `list_game_mod_profiles`, `create_game_mod_profile`, `apply_game_mod_profile`, `delete_game_mod_profile` |

**`mod_profile_flow.py` / `ModProfileFlowMixin`（10 个方法，432 行 + 类常量）**

| 行区间 | 方法 |
| --- | --- |
| :16645 | 类常量 `MOD_PROFILE_FILE_MAX_BYTES = 1024 * 1024`（从主类搬入本 mixin，`self.MOD_PROFILE_FILE_MAX_BYTES` 解析不变） |
| :16647–17078 | `_default_mod_profile_output_path`, `_normalize_mod_profile_output_path`, `_normalize_mod_profile_input_path`, `_normalize_mod_profile_plan`, `_mod_profile_export_entry`, `_plugin_version_safe`, `export_game_mod_profile`, `inspect_game_mod_profile_file`, `plan_game_mod_profile_import`, `apply_game_mod_profile_import` |

> 文件体量余量：`mods_flow.py` ≈1392 + 头/导入 ≈40 + MOD 常量 37 ≈ **1470 行（<1500，偏紧）**。若实测超限，把 :15598–15738（5 个方法 141 行）并入 `mod_install_flow.py`（该文件 908+141≈1050），或单开 `mod_state_flow.py`。

### 9.3 常量与类属性迁移

- `MOD_ZIP_MAX_FILES`(234) `MOD_ZIP_MAX_BYTES`(235) `MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS`(238) `MOD_METADATA_AUTOFILL_CONFIDENCE`(241) `MOD_URL_*`(245–251,253,265) `MOD_THUNDERSTORE_DOWNLOAD_TEMPLATE`(267) → **`mods_flow.py`**（它们的使用点 :15030/:15079–15088/:15234/:15427–15559/:15591 都在本文件）；
- `MOD_EXECUTABLE_WARNING`(243) → **`mod_install_flow.py`**（使用点 :15794、:16025）；
- `MOD_PROFILE_FILE_MAX_BYTES`(16645) → **`mod_profile_flow.py`**。
- 主文件删除 :233–269 常量块；测试读取点（`test_mod_advanced_integration.py:1645`）改为对应新模块。

### 9.4 内部引用修正（4 处）

| 位置 | 现写法 | 改为 |
| --- | --- | --- |
| :14611 `_mod_game_appid` | `isinstance(self, TianyiService)` | `isinstance(self, ModsFlowMixin)`（`TianyiService` 继承它，语义等价；测试 `TianyiService._mod_game_appid(plain_record,…)` 无绑定调用行为不变） |
| :15384 `_download_mod_archive` | `TianyiService._mod_url_header(...)` | `self._mod_url_header(...)` |
| :16748 `_mod_profile_export_entry` | `TianyiService._mod_priority(...)` | `ModProfileFlowMixin._mod_priority(...)` 或 `self`（staticmethod，均可） |
| :16750 `_mod_profile_export_entry` | `TianyiService._sanitize_mod_source(...)` | `ModProfileFlowMixin._sanitize_mod_source(...)`（classmethod；`cls` 解析仍在本类） |

### 9.5 需要新增的导入（精确）

```python
# 三文件公共：stdlib
import asyncio, hashlib, importlib, ipaddress, json, os, re, shutil, subprocess, tempfile, time
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote, unquote, urljoin, urlparse
import aiohttp
# 既有叶子模块
from archive_bundle import looks_like_multi_volume_name
import community_client
import config
import profile_share_client
from tianyi_store import TianyiInstalledGame
# 阶段 1A 之后：
from service_common import _launch_external, _safe_int
```

主文件可删除的"仅 mods 使用"导入 4 个：`importlib`、`ipaddress`、`unquote`、`urljoin`（注意 `quote` 还被 login 用 3 次，必须保留）；其余（`subprocess`/`shutil`/`tempfile`/`hashlib`/`json`/`re`/`os`/`aiohttp`/`looks_like_multi_volume_name`/`community_client`/`profile_share_client`）主文件仍被其它域使用，保留。

### 9.6 测试修改清单（11 行 + 1 个新契约测试）

| 文件:行 | 现内容 | 改为 |
| --- | --- | --- |
| `tests/test_mod_advanced_integration.py:1195,1211,1220,1230` | `setattr(svc_module, "_launch_external", …)` | `setattr(mod_install_flow, "_launch_external", …)` |
| `tests/test_loader_lifecycle_integration.py:215` | 同上 | `mod_install_flow._launch_external` |
| `tests/test_mod_manager_integration.py:464` | `svc_module.MOD_ZIP_MAX_FILES` | `mods_flow.MOD_ZIP_MAX_FILES` |
| `tests/test_mod_manager_integration.py:471` | `svc_module.MOD_ZIP_MAX_BYTES` | `mods_flow.MOD_ZIP_MAX_BYTES` |
| `tests/test_mod_source_integration.py:722` | `svc_module.MOD_URL_DOWNLOAD_ALLOW_HTTP` | `mods_flow.MOD_URL_DOWNLOAD_ALLOW_HTTP` |
| `tests/test_mod_source_integration.py:990,1006` | `svc_module.MOD_URL_MAX_DOWNLOAD_BYTES` | `mods_flow.MOD_URL_MAX_DOWNLOAD_BYTES` |
| `tests/test_mod_advanced_integration.py:1645` | 读 `svc_module.MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS` | 读 `mods_flow.MOD_ARCHIVE_TOOL_TIMEOUT_SECONDS` |

> `svc_module.tempfile` / `svc_module.aiohttp` / `svc_module.subprocess` 这类 patch 的是**全局模块对象**，不改。
> 4 个测试文件各加一行 `import mods_flow, mod_install_flow`。

新增 `tests/test_mods_flow_mixin.py`（≈60 行）：`issubclass(TianyiService, ModsFlowMixin/ModInstallFlowMixin/ModProfileFlowMixin)`；3 个类的关键方法 `hasattr`；`MOD_*` 常量在 `mods_flow`；无反向 import（读源码断言）。

### 9.7 预期 diff 大小

| 文件 | 变化 |
| --- | --- |
| `py_modules/tianyi_service.py` | **≈−2,770 行**（2,732 方法 + 37 常量 + 1 类常量 + 4 无引用 import，+3 行 mixin import） |
| `py_modules/mods_flow.py` | **新增 ≈1,470 行** |
| `py_modules/mod_install_flow.py` | **新增 ≈985 行** |
| `py_modules/mod_profile_flow.py` | **新增 ≈475 行** |
| `tests/`（4 文件） | ≈±12 行 patch 目标 + 新增契约测试 ≈60 行 |
| `docs/`（ARCHITECTURE/DEVELOPMENT/CHANGELOG） | ≈±30 行 |
| **合计** | 净增 ≈+150 行（头/导入/重复小 helper），`git diff --stat` ≈ 5.8k changed lines，其中 2.7k 行纯移动 |

`git diff -M` 无法按 rename 识别（内容跨 3 个文件），评审用 `--color-moved=dimmed-zebra` + 分 3 个逻辑 commit（常量+mods_flow、mod_install_flow、mod_profile_flow+测试）便于逐块确认"删除行 = 新增行"。

### 9.8 风险与回滚

- **风险：低**。已识别风险与对策：
  1. 11 处 module-level patch 目标迁移 → 清单固定，且 1293 例测试会立即暴露漏改；
  2. 4 处类限定引用 → `grep` 断言新文件 0 处 `TianyiService.`；
  3. `MOD_*` 常量是"可被测试改值"的模块级全局 → 必须定义在实际使用它的模块，避免 `from X import CONST` 值拷贝导致 patch 失效（本清单已按使用点分配）；
  4. `mods_flow.py` 逼近 1500 行 → 超限时按 §9.2 备注再切一块。
- **回滚**：revert 该 PR（3 个纯移动 commit），无数据/状态格式变化；回滚后 `python -m compileall` + 全量测试即可确认恢复。
- **如果团队要求"第一个 PR 更小"**：可只落 `mods_flow.py`（57 方法 / 1392 行），`mod_install_flow`/`mod_profile_flow` 紧随其后 2 个 PR（均在同一阶段 1B 内）。

---

## 10. 测试矩阵

### 10.1 命令

```powershell
# 全量（每阶段合并前必跑）
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m pytest -q
# 期望：2894 passed（含新增契约测试后数量只增不减）

# 定向（示例：阶段 1B mods）
& '…python.exe' -m pytest tests/test_mod_source.py tests/test_mod_loader.py tests/test_mod_archive.py tests/test_mod_game_state.py tests/test_mod_profile_io.py tests/test_mod_metadata.py tests/test_mod_manager.py tests/test_mod_advanced_integration.py tests/test_mod_source_integration.py tests/test_loader_lifecycle_integration.py tests/test_mod_manager_integration.py tests/test_mod_profile_io_integration.py -q

# 静态检查（阶段 0 起）
ruff check .; python -m mypy; python -m compileall -q main.py py_modules tests
```

### 10.2 每阶段定向测试

| 阶段 | 定向测试文件（用例数） | 新增契约测试 |
| --- | --- | --- |
| 0 | 全量 + `--collect-only` 快照 | `test_service_contract.py` |
| 1A | 全量（应 0 diff 全绿） | 同上 |
| 1B mods | 上表 12 个 mod/loader 文件（1,293） | `test_mods_flow_mixin.py` |
| 1C diag/storage | `test_diagnostics`(7) `test_storage_options`(10) `test_storage_cleanup`(4) `test_download_queue`(78) `test_emulator_health`(86) `test_log_path`(24) `test_update_flow`(3) `test_plugin_import`(2) | `test_diagnostics_flow_mixin.py` |
| 1D community | `test_community_client`(16) `test_community_governance`(41) `test_game_community`(8) `test_shared_profiles`(38) `test_feature_integration`(21) | `test_community_flow_mixin.py` |
| 2A install | `test_install_pipeline`(31) `test_install_reliability`(22) `test_batch_install`(7) `test_resume_probe`(10) `test_reinstall`(4) `test_backend_fixes`(23) `test_emulator`(73) `test_executable_name`(2) `test_steam_shortcut_flow`(6) `test_update_install`(4) `tests/sim/test_install_sim`(5) `tests/sim/test_restart_sim`(7) `tests/sim/test_aria2_fault_sim`(8) | `test_install_flow_mixin.py` |
| 2B cloudsave | `test_cloud_auto`(9) `test_cloud_save_version`(22) `test_emulator_saves`(34) `tests/sim/test_cloud_save_sim`(9) `tests/sim/test_restore_sim`(2) `test_backend_fixes`(23) `test_feature_integration`(21) | `test_cloud_save_flow_mixin.py` |
| 3A login | `test_baidu_integration`(8) `test_baidu_qr`(21) `test_baidu_client`(1) `test_baidu_openapi_client`(5) `test_baidu_health`(1) `test_tls_bundle`(2) `test_service_safety`(22) | `test_login_flow_mixin.py` |
| 3B panel | `test_task_center`(115) `test_task_center_service`(26) `test_backend_fixes`(23) | `test_panel_flow_mixin.py` |
| 3C covers | `test_game_catalog`(50) `test_catalog_platform`(12) `test_catalog_update`(6) `test_json_catalog`(9) `test_catalog_providers`(3) `test_export_remote_catalog`(4) `test_cover_proxy`(3) `test_builtin_catalog`(1) `test_committed_catalog_json`(3) `test_catalog_signature`(1) | `test_catalog_flow_mixin.py` |
| 4 | 上述 + `test_playtime_stats`(61) `test_library_prefs`(14) `test_game_profiles`(39) `test_shared_profiles`(38) `test_save_vault`(88) `test_backup_migrate`(58) `test_local_import`(102) `test_steam_library`(7) `test_models`(28) + 全量 | 各域契约文件 |

> 注：测试全部离线；`test_utils.py` 的端口用例在机器高负载时偶发超时（`docs/DEVELOPMENT.md:345` 已记录），重跑即可，不算拆分回归。

### 10.3 每 PR 必跑的"契约检查"（可脚本化，附录 B）

1. `pytest -q` 全绿；
2. `git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json` 为空；
3. 新模块无 `import tianyi_service`、无 `TianyiService.` 引用；
4. `python -m compileall` + `ruff check` + `python -m mypy`；
5. 主文件行数 ≤ 本阶段预算（契约测试的 ratchet 断言）；
6. 每个新增 `*_flow.py` / `service_common.py` ≤ 1500 行。

---

## 11. 验收标准（Definition of Done）

### 11.1 最终状态

- [ ] `py_modules/tianyi_service.py` **< 1500 行**（预期 ≈470）；
- [ ] 所有新 Python 文件 **< 1500 行**（ROADMAP §1 验收）；
- [ ] `TianyiService` 只保留编排/生命周期/状态：`__init__`、`initialize`、`shutdown`、`maintenance_tick`、`get_settings`/`update_settings`、mixin import 与 re-export；
- [ ] `main.py` / `tianyi_http.py` / `py_modules/__init__.py` / `plugin.json` 在全部拆分 PR 中 **零 diff**（RPC + HTTP 契约不变）；
- [ ] 2894+ 测试全绿；每阶段新增契约测试；`test_service_contract.py` 冻结 460 个方法名与模块级 import 面；
- [ ] `docs/ARCHITECTURE.md` + `.en.md` 的目录图/分层图/引用已同步（引用改为方法名锚点，避免行号漂移）；`docs/DEVELOPMENT.md` + `.en.md` 测试清单、`CHANGELOG.md`、`ROADMAP.md` 状态同步；
- [ ] `ruff check` 0 error（新模块按严规则）；mypy 白名单（所有新模块）0 error；`python -m compileall` 通过；
- [ ] 打包冒烟：`bash scripts/package.sh --out-dir /tmp/freedeckcy-package` 产出的 zip 含全部新 `py_modules/*.py`（PACKAGE_DIRS 自动复制），结构与 `freedeckCY/plugin.json` 不变；
- [ ] 手工冒烟（Linux/SteamOS）：安装（单包+分卷）、启动、卸载、云存档上传、恢复 plan、百度扫码登录、面板首屏、目录刷新、Mod 安装/启停、Profile 导出导入；
- [ ] 每个阶段可独立回滚（单 commit revert），无 `state.json`/manifest 格式变化。

### 11.2 每阶段 Gate

| 阶段 | 主文件行数上限 | 必须全绿 |
| --- | --- | --- |
| 0（护栏） | 17,130（不动业务） | pytest 2894+ / ruff / mypy / compileall / 契约测试 |
| 1（1A–1D） | ≤ 13,000 | 上述 + mod/diag/community 定向 + 新契约测试 |
| 2（2A–2B） | ≤ 8,000 | 上述 + install/cloud/sim 定向 + 手工安装/云存档冒烟 |
| 3（3A–3C） | ≤ 4,700 | 上述 + login/panel/catalog 定向 + 登录/面板冒烟 |
| 4（收尾） | **< 1,500** | 全量 + 全文件 <1500 + 打包冒烟 + 手工全流程 |

---

## 12. 风险清单与回滚

| 风险 | 等级 | 触发场景 | 对策 |
| --- | --- | --- | --- |
| 测试 patch 目标失效（模块级全局解析变化） | **高** | 任何搬家 | §3.5 规则 + 每 PR 用附录 B 扫描 + 定向测试先红后绿 |
| 类限定 `TianyiService.` 引用在 mixin 中 NameError | 高（易发现） | mods/profiles/savevault/localimport | §3.6 清单 + CI ruff F821 + 新模块 grep 断言 |
| 反向 import 造成循环导入 | 中 | 不小心 `from tianyi_service import ...` | 契约测试 NO_REVERSE_IMPORT + 单模块 import 冒烟 |
| MRO/同名方法覆盖 | 低 | 不同 mixin 重名 | 搬迁前用 AST 做全类方法名唯一性检查；冲突时按域前缀改名并同步契约快照 |
| 常量 `from X import CONST` 值拷贝导致测试 patch 失效 | 中 | MOD_*/CLOUD_SAVE_* 等可改值常量 | 常量定义在"实际使用它的模块"；测试 patch 目标与定义模块一致 |
| 拆分 PR 顺手改逻辑 | 高（人为） | 看到 bug 想修 | 明文规则：拆分 PR 只允许"移动+import+引用改名"，行为修复单独 PR；用 `git diff -M` 抽查删除/新增一致 |
| 文档行号漂移（104 处 `tianyi_service.py:行号` 引用） | 中 | 每阶段 | 阶段 0 起把关键引用改成方法名锚点；每阶段文档同步任务列入 DoD |
| 并行任务冲突（同工作树的 release/packaging/护栏改动） | 中 | 多人同时改 | 各阶段开始前 `git pull --rebase`；只动本阶段声明的文件；`main.py`/`packaging` 脚本不碰 |
| 恢复 plan/apply 真实写文件的既有风险 | 中 | 云存档阶段 | 拆分不改逻辑；ROADMAP §3 的补测试任务独立推进；拆分 PR 用现有测试 + 手工 plan（不 apply）验证 |
| 大文件新模块（>1500） | 低 | mods/cloud/install/login | 按 §9/§6/§7 预分区；契约测试断言行数上限 |

**回滚总则**：每阶段一个独立 commit/PR，纯搬迁，无数据迁移 → `git revert <commit>` 即回到上一版；回滚后重装插件包 / 重启 Decky 即可，`state.json` 无需迁移。发现行为差异时优先 revert 再定位，不在拆分 PR 上叠加修复。

---

## 附录 A：行号预算推导

| 阶段 | 移出内容 | 阶段末 `tianyi_service.py` |
| --- | --- | --- |
| 起始 | — | 17,130 |
| 1A | helper/常量/异常 421 行（149–569） | 16,709 |
| 1B | mods 2,732 方法 + 37 常量 + 1 类常量 ≈2,770 | 13,939 |
| 1C | diagnostics/storage 617 | 13,322 |
| 1D | community 442 | 12,880 |
| 2A | install/uninstall/preflight + 后处理调度 2,350 | 10,530 |
| 2B | cloud saves 2,782 | 7,748 |
| 3A | login 2,060 | 5,688 |
| 3B | panel 206 | 5,482 |
| 3C | covers/catalog 1,045 | 4,437 |
| 4 | tasks 476 + installed/scan 679 + profiles 952 + savevault 698 + localimport 552 + playtime 519 + library 90 = 3,966 | **≈471（<1500 ✅）** |

> 最终保留内容 = `__init__` 137 + 生命周期（initialize 27 + shutdown 48 + maintenance_tick 72）+ settings 72 + import/re-export ≈120 ≈ 471 行。

> 数字含方法间空行，按 AST `end - start + 1` 统计；落地时以契约测试 ratchet 为准，允许 ±5% 偏差。

## 附录 B：拆分前后必跑的检索命令

```powershell
# 1) 测试的模块级 patch 点（每 PR 对照，确认全部迁移）
Select-String -Path tests/*.py,tests/sim/*.py -Pattern 'monkeypatch\.setattr\((svc_module|svc|tianyi_service)[,.]|setattr\("tianyi_service'
# 2) 类限定引用 / isinstance（新模块必须 0）
Select-String -Path py_modules/tianyi_service.py,py_modules/*_flow.py -Pattern 'TianyiService\.|isinstance\(self, TianyiService\)'
# 3) 反向 import（必须 0）
Select-String -Path py_modules/*_flow.py,py_modules/service_common.py -Pattern 'import tianyi_service|from tianyi_service'
# 4) 公共 import 契约
Select-String -Path main.py,py_modules/tianyi_http.py -Pattern 'from tianyi_service import'
# 5) 行数预算
(Get-Content py_modules/tianyi_service.py).Count
# 6) 主文件方法快照（与 tests/test_service_contract.py 对拍）
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -c "import ast,sys; t=ast.parse(open('py_modules/tianyi_service.py',encoding='utf-8').read()); c=[n for n in t.body if isinstance(n,ast.ClassDef) and n.name=='TianyiService'][0]; print(len({n.name for n in c.body if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}))"
# 7) 移动完整性（每个搬迁 commit：删除行数 ≈ 新增行数，排除头/导入差异）
git diff -M --stat; git diff --color-moved=dimmed-zebra
# 8) 契约文件零 diff
git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json
```
