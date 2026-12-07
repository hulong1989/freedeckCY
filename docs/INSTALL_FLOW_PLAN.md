# freedeckCY 安装域拆分执行计划（INSTALL_FLOW_PLAN，阶段 2A 执行规格）

> 状态：**已完成（v0.41.0）**：`install_flow.py`（27 方法 / 1,085 行）+ `install_post_flow.py`（26 方法 / 1,132 行）已落地，主文件 13,226 → 11,103 行，全量 2,871 tests。以下保留原始执行计划作为历史参考。
> 上位方案：[REFACTOR_PLAN.md §6.1](REFACTOR_PLAN.md)（原文：`install_flow.py` 27 方法 / ≈956 行 + `install_post_flow.py` 26 方法 / ≈1,070 行）；通用规则见 [REFACTOR_PLAN.md §3](REFACTOR_PLAN.md)；并行域计划见 [CLOUD_SAVE_FLOW_PLAN.md](CLOUD_SAVE_FLOW_PLAN.md) / [DIAGNOSTICS_FLOW_PLAN.md](DIAGNOSTICS_FLOW_PLAN.md) / [REMAINING_FLOW_PLAN.md](REMAINING_FLOW_PLAN.md)。
> 目标：把 [`py_modules/tianyi_service.py`](../py_modules/tianyi_service.py) 中**安装 / 卸载 / 分组收尾调度 / 安装收尾（解压→Steam 注册）**共 **53 个方法（方法体 2,038 行，物理块 2,088 行）** 拆到两个新文件：
>
> - [`py_modules/install_flow.py`](../py_modules/install_flow.py) — `InstallFlowMixin`（27 方法）
> - [`py_modules/install_post_flow.py`](../py_modules/install_post_flow.py) — `InstallPostFlowMixin`（26 方法）
>
> **不改变任何 RPC / HTTP / 状态格式契约**；纯代码搬迁（唯一允许的文本改动见 §3.3 `_task_to_view` 注解）。

---

## 0. TL;DR

| 项目 | 结论 |
| --- | --- |
| 目标文件 | `py_modules/install_flow.py`（`InstallFlowMixin`）+ `py_modules/install_post_flow.py`（`InstallPostFlowMixin`），均为新建文件 |
| 搬运量 | **53 方法 / 2,038 行方法体 / 2,088 行物理块**（27 + 26，逐方法清单见 §2） |
| 主文件变化 | 相对公式：**`N0 − 2,150 ± 5%`**（`N0` = 执行前实测行数，见 §1.2）。按两个快照估算：S0 `14,340` → **≈12,190**；若 1A/1D 已合入（S1 `13,866`）→ **≈11,720** |
| 新文件体量 | `install_flow.py` **≈1,080–1,120 行**；`install_post_flow.py` **≈1,140–1,180 行**；均 `< 1500`（硬约束），余量 > 300 行 |
| 状态 / `__init__` | **零改动**：53 方法读取 14 个实例属性（`_install_locks` / `_lock` / `_post_process_jobs` / `_post_process_failures` / `_readd_attempts` / `_refresh_lock` / `_playtime_lock` / `_playtime_sessions` / `aria2` / `seven_zip` / `store` / `catalog` / `plugin` / `plugin_dir`），全部已在 `__init__` 初始化（实测 AST 断言通过） |
| 跨域出边 | **19 个 callee / 32 次调用**（详见 §5.1），全部 `self.` 继承调用；**0** 个 `TianyiService.` 类限定引用、**0** 个 `isinstance(self, TianyiService)` |
| 跨域入边 | **9 个 callee / 14 条边** 来自不搬的方法（§5.2），含 `maintenance_tick` / `refresh_tasks` / `initialize` 等；另有 `main.py` 6 个 RPC 调用点、`tianyi_http.py` 4 个调用点（§5.5） |
| 新文件互调 | **4 条边**：`install_flow`→`install_post_flow`：`_install_lock_for`、`_post_process_completed_task`；反向：`_group_install_lead`、`_install_group_members`。全部经 `self.`（MRO 合法），**不要** `from install_post_flow import ...` |
| **前置条件（硬）** | 阶段 1A 的 `service_common.py` 当前**不完整**（工作区仅有 `_safe_int` / `_is_within_dir` / `_launch_external`）；本 PR 第一个 commit 必须先补齐 **10 个 helper + 2 个异常类 + 3 个分享 URL helper**（§3.3）。否则新模块无法 import（禁止反向 import 主模块、禁止复制实现） |
| 测试改动 | **32 行模块级 patch 目标迁移**（7 个文件，逐行清单 §6.1）＋ 7 个文件各加 1 行新模块 import；**新增** `tests/test_install_flow_mixin.py`；`tests/test_service_contract.py` 追加 2 模块 / 2 mixin（该文件由并行任务新建，见 §6.3） |
| 定位基线 | 定向 **257 例**：`233 passed / 24 failed`，24 个失败**全部为 Windows 环境性**（clean HEAD 逐条复现，见 §8.3）；Linux / CI 目标全绿 |
| 最大风险 | ① 测试 patch 目标漏迁（安装链路会真连网络/Steam 或断言失真）；② 并行工作树行号漂移（本文件行号必须用 §1.3 重取）；③ `service_common` 前置未就绪就动手；④ 拆分 PR 顺手修 bug（明令禁止） |

---

## 1. 基线快照与行号漂移

### 1.1 两个快照

| 快照 | 来源 | `tianyi_service.py` | 类声明 | 说明 |
| --- | --- | --- | --- | --- |
| **S0（本计划主锚点）** | `git show HEAD:py_modules/tianyi_service.py`（commit `9bd61a4`，v0.38.0） | **14,340 行**，类 `TianyiService` @ `:514`，**369 方法** | `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin)` | 干净、可复现；**§2 表格的 S0 列即此快照**，评审以它为准 |
| **S1（写作时工作区）** | 2026-12-07T13:02:28 实测，`sha256=f35b5ef277f19d4e…`，622,996 B | **13,866 行**，类 @ `:482`，**349 方法** | 追加 `CommunityFlowMixin`（5 基类） | 阶段 1A 部分完成 + 1D（community）已落在工作树（未提交）；`service_common.py` 现有 `_safe_int` / `_is_within_dir` / `_launch_external`；**仍在变动** |

- 实测：**53 个目标方法在 S0 与 S1 中逐字节完全一致**（对每个方法 `ast.unparse` 比较，53/53 相同），因此本计划的"方法归属 / 依赖 / patch 面"结论对两个快照都成立；**只有行号需要重取**。
- 写作时工作树还有并行任务的在途产物（`community_flow.py`、`tests/test_service_contract.py`、`tests/test_cloud_save_plan_apply.py`、`docs/*_FLOW_PLAN.md` 等，见 `git status`）。**执行 2A 前必须先确认这些并行改动已落定或明确错开时间**（§7 第 0 步）。

### 1.2 行号漂移公式（S0 → S1，截至 2026-12-07 13:02）

| 区块 | S0 行号 | S1 行号 | 偏移 | 偏移来源 |
| --- | --- | --- | --- | --- |
| A 卸载（5 方法） | 6163–6381 | 6131–6349 | **−32** | 1A/1D 的模块级改动（import 收敛、helper `_is_within_dir` 迁出、常量 `COMMUNITY_BANNED_MESSAGE` 迁出） |
| B 安装入口/计划/建任务（9 方法） | 6444–6980 | 6412–6948 | **−32** | 同上 |
| C 分组恢复 + 后处理调度状态（9 方法） | 7049–7191 | 7017–7159 | **−32** | 同上 |
| D 后处理任务调度（2 方法） | 7497–7549 | 7465–7517 | **−32** | 同上 |
| E 预检（2 方法） | 8129–8195 | 8097–8163 | **−32** | 同上 |
| F 安装收尾内部实现（26 方法，连续块） | 10525–11593 | 10051–11119 | **−474** | −32 −442（1D community 20 方法块在 S0 `:9307–9750`，位于本块之前） |

> 若 1A 补齐 helper（必然发生，§3.3 会从主文件迁出 ~125 行模块级定义）或其它并行域（tasks/panel/login/covers 等）先合入，**偏移会继续变化**。执行前**必须**用 §1.3 重取，本文件所有 S1 行号只作方向参考。

### 1.3 行号重取命令（执行第 0 步必跑，只读）

PowerShell（repo 根目录）：

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
@'
import ast
import subprocess
import sys

# 默认读工作区；传 HEAD 则读干净 HEAD 版本（用于与 §2 的 S0 列核对），只读、不落盘。
if len(sys.argv) > 1 and sys.argv[1].upper() == "HEAD":
    src = subprocess.run(["git", "show", "HEAD:py_modules/tianyi_service.py"],
                         capture_output=True, text=True, encoding="utf-8").stdout
    label = "HEAD 9bd61a4"
else:
    src = open("py_modules/tianyi_service.py", encoding="utf-8").read()
    label = "workspace"
print("snapshot:", label)
tree = ast.parse(src)
cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TianyiService"][0]
methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
INSTALL_FLOW = ["_resolve_record_app_id","_can_remove_compatdata_dir","preview_uninstall","uninstall_installed_game","_uninstall_installed_game_impl","prepare_install","start_install","batch_install_games","create_tasks_for_game","_build_install_plan","_compact_baidu_share_ctx","_fetch_baidu_web_direct_url","_fetch_baidu_direct_url","_create_tasks_from_plan","_recover_unfinished_install_tasks","_install_group_members","_group_install_lead","_post_process_group_key","_post_process_backoff_active","_record_post_process_failure","_clear_post_process_failure","_give_up_post_process","_maybe_schedule_group_post_process","_schedule_post_process_task","_run_post_process_task","_preflight_probe_path","preflight_install"]
INSTALL_POST = ["_install_lock_for","_resolve_install_root","_post_process_completed_task","_cleanup_baidu_transfer_files","_quarantine_stale_aria2_sidecars","_wait_payload_settled","_precheck_archive_payload","_schedule_archive_repair","_install_payload","_compute_group_size_bytes","_finalize_group_install","_resolve_install_target_dir","_auto_register_task_to_steam","_auto_register_emulator_to_steam","_derive_display_title_for_steam","_find_declared_executable","_resolve_installed_executable_path","_find_path_by_leaf_name","_find_first_executable_candidate","_sanitize_path_segment","_is_archive_file","_safe_extract_tar","_assert_staging_safe","_extract_archive_to_dir","_merge_extracted_content","_merge_path"]
print("file lines:", len(src.splitlines()), "| class:", cls.lineno)
missing = [n for n in INSTALL_FLOW + INSTALL_POST if n not in methods]
print("missing:", missing)
for label, names in (("install_flow", INSTALL_FLOW), ("install_post_flow", INSTALL_POST)):
    print("\n==", label)
    total = 0
    for n in names:
        m = methods[n]; total += m.end_lineno - m.lineno + 1
        deco = ",".join(ast.unparse(d) for d in m.decorator_list)
        print("%-44s %5d-%-5d %3d %s" % (n, m.lineno, m.end_lineno, m.end_lineno - m.lineno + 1, ("@"+deco) if deco else ""))
    print("SUM_METHOD_LINES", total)
# 块边界（首个/末个方法 + 前后邻居），按相邻方法序自动求
order = [m.name for m in cls.body if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))]
for first, last in (("_resolve_record_app_id","_uninstall_installed_game_impl"),("prepare_install","_create_tasks_from_plan"),("_recover_unfinished_install_tasks","_maybe_schedule_group_post_process"),("_schedule_post_process_task","_run_post_process_task"),("_preflight_probe_path","preflight_install"),("_install_lock_for","_merge_path")):
    fi, li = order.index(first), order.index(last)
    prev_name = order[fi-1] if fi else None
    next_name = order[li+1] if li+1 < len(order) else None
    method_sum = sum(methods[x].end_lineno - methods[x].lineno + 1 for x in order[fi:li+1])
    deco = 1 if methods[first].decorator_list else 0
    physical = methods[last].end_lineno - (methods[first].lineno - deco) + 1
    print("BLOCK %s..%s prev=%s next=%s method_sum=%d physical_span=%d" % (first, last, prev_name, next_name, method_sum, physical))
'@ | & $py -
```

> 说明：本机 `pwsh` 实为 **Windows PowerShell 5.1**，`Get-Content` 默认按 ANSI 解码 UTF-8 文件会**吞行**（实测 `tests/sim/support.py`：Get-Content 342 行 vs 实际 353 行）；核对行号请一律用 Python / `read` 工具，必要时 `Get-Content -Encoding UTF8`。并行写盘时也可能读到中间态，所以每次开工都要重跑本脚本。
> 与 S0 核对：同一脚本末尾追加参数运行 `@'…'@ | & $py - HEAD`（脚本用 `git show` 读 HEAD，不写盘），输出应与 §2 的 S0 列一致。

### 1.4 与 REFACTOR_PLAN §6.1 的偏差（已逐条核实）

| # | REFACTOR_PLAN §6.1 原文 | 本计划实测结论 | 处理 |
| --- | --- | --- | --- |
| 1 | 安装域共 **62 方法**（§2.0/§2.1），§6.1 拆 27+26=53 | §6.1 的 53 个是**安装域本体**；另外 9 个是**任务域**方法（`_tasks_persist_signature`/`_task_local_path`/`_file_matches_expected_size`/`_verify_downloaded_file`/`_try_recover_task`/`_quarantine_download_file`/`_readd_task_download`）＋ 2 个面板应答方法（`clear_catalog_update_notice`/`clear_steam_restart_pending`），物理上夹在安装块之间 | **不搬**（§2.3 清单独列），避免把 tasks 域提前拆走 |
| 2 | §6.1 测试 patch 清单含 `_launch_external`、`probe_resume_support`、`fetch_access_token` 等"约 15–20 行" | 逐行实测：`_launch_external`（`launch_installed_game`/`open_installed_folder`）与 `probe_resume_support`（`_readd_task_download`）**只被不搬的方法使用** → 其 patch 目标**不迁移**。`fetch_access_token`/`fetch_download_url` 同时被搬走与不搬的方法使用 → **按测试路径分别处理**（§6.2） | 以 §6 清单为准 |
| 3 | §6.1 未点名的迁移点 | 实测还需迁移：`resolve_baidu_share` / `resolve_baidu_openapi_share_url`（`tests/test_baidu_integration.py:99/195`，走 `_build_install_plan`）、`emulator_status`（`tests/test_emulator.py:127/154/323`） | 已列入 §6.1 表 |
| 4 | §6.1 前置："阶段 1A 的 `service_common.py` 已就位" | 工作区 S1 只有 3 个 helper；安装域需要 **10 helper + 2 异常 + 3 分享 helper** 尚未迁出 | 增加 **commit 1（2A-0 前置）**，§3.3 给出精确清单 |
| 5 | §6.1 行数估算：27 方法 ≈956 行、26 方法 ≈1,070 行 | 实测方法体 **995 行 / 1,043 行**，物理块 **1,019 行 / 1,069 行**（含空行） | 新文件预估 ≈1,080–1,120 / ≈1,140–1,180，仍 `<1500` |
| 6 | §6.1 说"类限定引用 0" | 实测搬走的 53 方法内 `TianyiService.` / `isinstance(self, TianyiService)` **均为 0**，另有 4 个 `@staticmethod` | 保留装饰器原样搬运 |
| 7 | §3.7 建议基类顺序把 install 放前面 | 现状（S1）是**按拆分顺序追加到末尾**（`CommunityFlowMixin` 已在末尾） | 2A 也**追加到末尾**：`..., CommunityFlowMixin, InstallFlowMixin, InstallPostFlowMixin)`，最小化 diff |

---

## 2. 精确方法清单（S0 行号锚 = HEAD `9bd61a4`）

> 列说明：
> - **S0 / S1**：方法 `def` 行范围（`@staticmethod` 装饰器行不在范围内，需连同上一行一起移）；
> - **行数** = `end - start + 1`（不含装饰器行、不含方法间空行）；
> - **跨 mixin self 调用** = 调用了**不随本域搬迁**的方法（阶段 2A 时仍在主类；若 tasks/login/panel/covers/profiles 已被其它并行任务先拆，则自动解析到对应 mixin——**一律 `self.`，本 PR 不需要改调用点**）；
> - **同文件 self 调用** = 与本域其它方法之间的调用（新文件内 `self.` 自然成立）。⚠️ 例外：`install_flow` 表的 `_install_lock_for` / `_post_process_completed_task`、`install_post_flow` 表的 `_group_install_lead` / `_install_group_members` 属**两个新文件之间的互调**（§5.3），同样经 `self.`、不 import 对方模块。
> - 所有方法**方法体逐字不动**；无 `@classmethod`；4 个 `@staticmethod` 原样保留。

### 2.1 `install_flow.py` — `InstallFlowMixin`（27 方法，方法体 995 行，物理块 1,019 行）

| # | 方法 | S0 行（HEAD） | S1 行（工作区） | 行数 | 装饰器 | 跨 mixin self 调用（callee 不搬） | 同文件 self 调用 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `_resolve_record_app_id` | 6163–6172 | 6131–6140 | 10 | — | — | — |
| 2 | `_can_remove_compatdata_dir` | 6174–6182 | 6142–6150 | 9 | — | — | — |
| 3 | `preview_uninstall` | 6184–6208 | 6152–6176 | 25 | — | `_find_installed_record` | `_resolve_record_app_id` |
| 4 | `uninstall_installed_game` | 6210–6232 | 6178–6200 | 23 | — | `_find_installed_record` | `_install_lock_for`、`_uninstall_installed_game_impl` |
| 5 | `_uninstall_installed_game_impl` | 6234–6381 | 6202–6349 | 148 | — | `_build_installed_summary`、`_can_remove_install_path`、`_find_installed_record`、`_installed_record_session_key`、`_invalidate_panel_cache`、`_remove_installed_record_in_memory` | `_can_remove_compatdata_dir`、`_resolve_record_app_id` |
| 6 | `prepare_install` | 6444–6460 | 6412–6428 | 17 | — | — | `_build_install_plan` |
| 7 | `start_install` | 6462–6521 | 6430–6489 | 60 | — | `_invalidate_panel_cache`、`refresh_tasks` | `_build_install_plan`、`_create_tasks_from_plan` |
| 8 | `batch_install_games` | 6523–6580 | 6491–6548 | 58 | — | — | `start_install` |
| 9 | `create_tasks_for_game` | 6582–6603 | 6550–6571 | 22 | — | — | `start_install` |
| 10 | `_build_install_plan` | 6605–6823 | 6573–6791 | 219 | — | `_ensure_baidu_openapi_access_token`、`check_login_state` | — |
| 11 | `_compact_baidu_share_ctx` | 6825–6846 | 6793–6814 | 22 | — | — | — |
| 12 | `_fetch_baidu_web_direct_url` | 6848–6852 | 6816–6820 | 5 | — | — | — |
| 13 | `_fetch_baidu_direct_url` | 6854–6870 | 6822–6838 | 17 | — | `_ensure_baidu_openapi_access_token` | — |
| 14 | `_create_tasks_from_plan` | 6872–6980 | 6840–6948 | 109 | — | `apply_saved_download_speed_limit` | `_compact_baidu_share_ctx`、`_fetch_baidu_direct_url`、`_fetch_baidu_web_direct_url` |
| 15 | `_recover_unfinished_install_tasks` | 7049–7079 | 7017–7047 | 31 | — | — | — |
| 16 | `_install_group_members` | 7081–7095 | 7049–7063 | 15 | — | — | — |
| 17 | `_group_install_lead` | 7098–7109 | 7066–7077 | 12 | `@staticmethod` | — | — |
| 18 | `_post_process_group_key` | 7112–7113 | 7080–7081 | 2 | `@staticmethod` | — | — |
| 19 | `_post_process_backoff_active` | 7115–7120 | 7083–7088 | 6 | — | — | `_post_process_group_key` |
| 20 | `_record_post_process_failure` | 7122–7134 | 7090–7102 | 13 | — | — | `_post_process_group_key` |
| 21 | `_clear_post_process_failure` | 7136–7137 | 7104–7105 | 2 | — | — | `_post_process_group_key` |
| 22 | `_give_up_post_process` | 7139–7160 | 7107–7128 | 22 | — | — | `_install_group_members`、`_post_process_group_key` |
| 23 | `_maybe_schedule_group_post_process` | 7162–7191 | 7130–7159 | 30 | — | — | `_install_group_members`、`_post_process_backoff_active`、`_schedule_post_process_task` |
| 24 | `_schedule_post_process_task` | 7497–7515 | 7465–7483 | 19 | — | — | `_run_post_process_task` |
| 25 | `_run_post_process_task` | 7517–7549 | 7485–7517 | 33 | — | `_find_task` | `_clear_post_process_failure`、`_give_up_post_process`、`_install_group_members`、`_post_process_completed_task`、`_record_post_process_failure` |
| 26 | `_preflight_probe_path` | 8129–8137 | 8097–8105 | 9 | `@staticmethod` | — | — |
| 27 | `preflight_install` | 8139–8195 | 8107–8163 | 57 | — | — | `_preflight_probe_path` |

### 2.2 `install_post_flow.py` — `InstallPostFlowMixin`（26 方法，方法体 1,043 行，物理块 1,069 行）

> 26 个方法在 S0 中是**一个连续块**（`10525–11593`）：前接 `export_diagnostics_to_downloads`（S0 end 10523），后接 `_set_qr_login_state`（S0 11595）。

| # | 方法 | S0 行（HEAD） | S1 行（工作区） | 行数 | 装饰器 | 跨 mixin self 调用（callee 不搬） | 同文件 self 调用 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 1 | `_install_lock_for` | 10525–10532 | 10051–10058 | 8 | — | — | — |
| 2 | `_resolve_install_root` | 10534–10544 | 10060–10070 | 11 | — | — | — |
| 3 | `_post_process_completed_task` | 10546–10673 | 10072–10199 | 128 | — | `_invalidate_panel_cache`、`_task_local_path` | `_cleanup_baidu_transfer_files`、`_finalize_group_install`、`_group_install_lead`、`_install_group_members`、`_install_lock_for`、`_install_payload`、`_resolve_install_root`、`_resolve_install_target_dir` |
| 4 | `_cleanup_baidu_transfer_files` | 10675–10701 | 10201–10227 | 27 | — | `_ensure_baidu_openapi_access_token` | — |
| 5 | `_quarantine_stale_aria2_sidecars` | 10703–10719 | 10229–10245 | 17 | — | — | — |
| 6 | `_wait_payload_settled` | 10721–10763 | 10247–10289 | 43 | — | — | — |
| 7 | `_precheck_archive_payload` | 10765–10784 | 10291–10310 | 20 | — | — | — |
| 8 | `_schedule_archive_repair` | 10786–10806 | 10312–10332 | 21 | — | `_quarantine_download_file`、`_readd_task_download` | — |
| 9 | `_install_payload` | 10808–10898 | 10334–10424 | 91 | — | `_file_matches_expected_size`、`_task_local_path` | `_is_archive_file`、`_precheck_archive_payload`、`_quarantine_stale_aria2_sidecars`、`_schedule_archive_repair`、`_wait_payload_settled` |
| 10 | `_compute_group_size_bytes` | 10900–10913 | 10426–10439 | 14 | — | `_task_local_path` | — |
| 11 | `_finalize_group_install` | 10915–11041 | 10441–10567 | 127 | — | `_find_installed_record`、`_invalidate_panel_cache`、`_task_local_path` | `_auto_register_task_to_steam`、`_compute_group_size_bytes` |
| 12 | `_resolve_install_target_dir` | 11043–11070 | 10569–10596 | 28 | — | — | `_sanitize_path_segment` |
| 13 | `_auto_register_task_to_steam` | 11072–11140 | 10598–10666 | 69 | — | `_profile_install_launch_options`、`_profile_install_overrides`、`_profile_install_proton_tool`、`resolve_catalog_cover` | `_auto_register_emulator_to_steam`、`_derive_display_title_for_steam`、`_resolve_installed_executable_path` |
| 14 | `_auto_register_emulator_to_steam` | 11142–11304 | 10668–10830 | 163 | — | `_profile_install_overrides`、`resolve_catalog_cover` | `_derive_display_title_for_steam` |
| 15 | `_derive_display_title_for_steam` | 11306–11319 | 10832–10845 | 14 | — | — | — |
| 16 | `_find_declared_executable` | 11321–11337 | 10847–10863 | 17 | — | — | `_find_path_by_leaf_name` |
| 17 | `_resolve_installed_executable_path` | 11339–11374 | 10865–10900 | 36 | — | — | `_find_declared_executable`、`_find_first_executable_candidate`、`_find_path_by_leaf_name`、`_sanitize_path_segment` |
| 18 | `_find_path_by_leaf_name` | 11376–11392 | 10902–10918 | 17 | — | — | — |
| 19 | `_find_first_executable_candidate` | 11394–11429 | 10920–10955 | 36 | — | — | — |
| 20 | `_sanitize_path_segment` | 11431–11444 | 10957–10970 | 14 | — | — | — |
| 21 | `_is_archive_file` | 11446–11452 | 10972–10978 | 7 | — | — | — |
| 22 | `_safe_extract_tar` | 11454–11468 | 10980–10994 | 15 | — | — | — |
| 23 | `_assert_staging_safe` | 11471–11477 | 10997–11003 | 7 | `@staticmethod` | — | — |
| 24 | `_extract_archive_to_dir` | 11479–11527 | 11005–11053 | 49 | — | — | `_assert_staging_safe`、`_merge_extracted_content`、`_safe_extract_tar` |
| 25 | `_merge_extracted_content` | 11529–11559 | 11055–11085 | 31 | — | — | `_merge_path` |
| 26 | `_merge_path` | 11561–11593 | 11087–11119 | 33 | — | — | `_merge_path`（递归） |

### 2.3 相邻但**不搬**的方法（防误删；夹在安装块之间）

| 方法 | S0 行 | S1 行 | 归属 / 原因 |
| --- | --- | --- | --- |
| `_tasks_persist_signature` | 6982–6998 | 6950–6966 | tasks 域（阶段 4A `tasks_flow.py`）——任务持久化，不是安装计划 |
| `_task_local_path` | 7000–7007 | 6968–6975 | tasks 域（安装收尾通过 `self.` 调用） |
| `_file_matches_expected_size` | 7009–7018 | 6977–6986 | tasks 域 |
| `_verify_downloaded_file` | 7020–7037 | 6988–7005 | tasks 域 |
| `clear_catalog_update_notice` | 7039–7042 | 7007–7010 | 面板应答方法（只读 `_catalog_update_notice` 状态），留在主类 |
| `clear_steam_restart_pending` | 7044–7047 | 7012–7015 | 面板应答方法（只写 `_steam_restart_pending` 状态），留在主类 |
| `_try_recover_task` | 7193–7227 | 7161–7195 | tasks 域（`refresh_tasks` 用） |
| `_quarantine_download_file` | 7229–7247 | 7197–7215 | tasks 域（`_schedule_archive_repair` 通过 `self.` 调用） |
| `_readd_task_download` | 7249–7379 | 7217–7347 | tasks 域（安装收尾失败重下通过 `self.` 调用；也是 `_fetch_baidu_*` 的反向调用方） |

> 同理：`update_settings`（S0 `6383–6442` / S1 `6351–6410`）夹在 A 块与 B 块之间，属 core，**不要删**；`_refresh_tasks_locked`（S0 `7386–7495` / S1 `7462` 附近）在 D 块之前，属 tasks 域，**不要删**；`verify_installed_game`（S0 `8075–8126`）在 E 块之前，属 installed 域。

### 2.4 清单自检（执行前跑）

- 直接跑 **§1.3 重取脚本**：要求输出 `missing: []`，且 53 行方法与 §2 表格逐行一致（方法名顺序、行数一致；S0 列以 `git show HEAD:...` 版本跑同一脚本核对）。
- 额外断言：53 个名字在 `TianyiService` 自身定义中**全部存在**、在现有 5 个 mixin 中**全部不存在**（搬迁前），用 §1.3 脚本尾部自行加两行 `assert` 即可（只读，不改文件）。

---

## 3. 新文件规格

### 3.1 `py_modules/install_flow.py`（`InstallFlowMixin`）

**文件头 docstring（中文风格与 `update_flow.py` / `community_flow.py` 一致）：**

```python
"""安装 / 卸载 / 安装收尾调度编排。

从 tianyi_service.TianyiService 拆出的安装域前半（P0 渐进拆分，阶段 2A-1）：
- 卸载预览/执行与 compatdata 清理；
- 安装入口（prepare / start / batch / create_tasks）与安装计划构建；
- 分组安装恢复、后处理调度与退避重试状态；
- 安装前环境自检（preflight）。

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
跨文件协作（install_post_flow）一律 self.xxx()，不 import 其它 *_flow 模块。
"""
```

**导入清单（精确；缺一个都会在 ruff F821 / 运行时暴露）：**

```python
from __future__ import annotations

import asyncio
import os
import shutil
import time
import uuid
from typing import Any, Dict, List, Optional, Sequence

import config
from baidu_client import BaiduApiError, fetch_baidu_download_url, resolve_baidu_share
from baidu_openapi_client import (
    BaiduOpenApiError,
    fetch_baidu_openapi_download_url,
    is_baidu_openapi_auth_error,
    resolve_baidu_openapi_share_url,
)
from emulator_manager import emulator_name_for_platform, emulator_status
from service_common import (
    _describe_exception,
    _dir_size_bytes,
    _disk_free_bytes,
    _format_size_bytes,
    _is_terminal,
    _now_wall_ts,
    _redact_text,
    _safe_int,
    _share_provider,
    _task_to_view,
)
from steam_shortcuts import find_compatdata_dirs, remove_tianyi_shortcut, resolve_tianyi_shortcut_sync
from tianyi_client import TianyiApiError, fetch_access_token, fetch_download_url, resolve_share
from tianyi_store import TianyiInstalledGame, TianyiTaskRecord
```

> 导入来源对照（S0 行号）：
>
> | 名字 | 现在在哪（S0） | 新模块怎么拿 |
> | --- | --- | --- |
> | `_safe_int` | `service_common.py` 已有 | `from service_common import _safe_int` |
> | `_describe_exception` / `_dir_size_bytes` / `_format_size_bytes` / `_is_terminal` / `_now_wall_ts` / `_redact_text` / `_task_to_view` / `_disk_free_bytes` / `_share_provider` | `tianyi_service.py` 模块级 def（153 / 335 / 373 / 448 / 281 / 497 / 423 / 413 / 319） | **commit 1 先迁入 `service_common.py`**（§3.3），再 `from service_common import ...` |
> | `emulator_status` / `emulator_name_for_platform` | `tianyi_service.py:78`（`from emulator_manager import ...`） | `from emulator_manager import ...` |
> | `find_compatdata_dirs` / `remove_tianyi_shortcut` / `resolve_tianyi_shortcut_sync` | `tianyi_service.py:118`（`from steam_shortcuts import ...`） | `from steam_shortcuts import ...` |
> | `TianyiApiError` / `fetch_access_token` / `fetch_download_url` / `resolve_share` | `tianyi_service.py:130`（`from tianyi_client import ...`） | `from tianyi_client import ...` |
> | `BaiduApiError` / `fetch_baidu_download_url` / `resolve_baidu_share` | `tianyi_service.py:56`（`from baidu_client import ...`） | `from baidu_client import ...` |
> | `BaiduOpenApiError` / `fetch_baidu_openapi_download_url` / `is_baidu_openapi_auth_error` / `resolve_baidu_openapi_share_url` | `tianyi_service.py:64`（`from baidu_openapi_client import ...`） | `from baidu_openapi_client import ...` |
> | `TianyiInstalledGame` / `TianyiTaskRecord` | `tianyi_service.py:142`（`from tianyi_store import ...`） | `from tianyi_store import ...`（`TianyiInstalledGame` 仅出现在类型注解；`TianyiTaskRecord` 在 `_create_tasks_from_plan` 里**实例化**，必须真 import） |
> | `config` / `asyncio` / `os` / `shutil` / `time` / `uuid` | 模块对象导入 | 原样 `import`（**模块对象必须同一份**，否则 §6 的模块对象 patch 失效） |

**常量块（从主文件迁入；S0 行号见括号，带原有中文注释）：**

```python
# 安装收尾异常的后台自动重试上限：退避重试到上限后转为终态失败（避免永久重试刷日志）。
# 用户修复目录/空间后仍可在任务上手动“重试”，会重新获得重试次数。
POST_PROCESS_MAX_ATTEMPTS = 5            # S0 :171
# 安装空间估算系数（压缩包 -> 解压后），仅用于给用户提示，不作为硬性拦截。
INSTALL_SPACE_ESTIMATE_FACTOR = 1.5      # S0 :175
# 安装前环境自检的磁盘剩余空间下限（真正的空间校验在安装计划里按文件大小做）。
PREFLIGHT_MIN_FREE_BYTES = 512 * 1024 * 1024   # S0 :177
# 批量安装：单次最多 20 个（先去重再截断）。
BATCH_INSTALL_MAX_GAMES = 20             # S0 :279
```

> `EXTRACT_FREE_SPACE_MARGIN`（S0 `:173`）与 `ARCHIVE_SUFFIXES`（S0 `:224`）**不归本文件**，归 `install_post_flow.py`（§3.2）。
> `PREFLIGHT_MIN_FREE_BYTES` 在 REFACTOR_PLAN §5.3 曾建议放 `service_common`；实测它**只被搬走的 `preflight_install` 使用**，放本模块并 re-export（§4.1）即可，减少 `service_common` 面积。

**类与方法顺序（5 个分节，对应 §2.1 的 5 个物理子块）：**

```python
class InstallFlowMixin:
    """安装 / 卸载入口编排；由 TianyiService 继承。"""

    # 1) 卸载（uninstall）—— S0 6163–6381
    _resolve_record_app_id … preview_uninstall / uninstall_installed_game / _uninstall_installed_game_impl

    # 2) 安装入口 / 计划 / 建任务（prepare / plan / create tasks）—— S0 6444–6980
    prepare_install / start_install / batch_install_games / create_tasks_for_game
    _build_install_plan / _compact_baidu_share_ctx / _fetch_baidu_web_direct_url
    _fetch_baidu_direct_url / _create_tasks_from_plan

    # 3) 分组安装恢复与后处理退避状态（group / backoff）—— S0 7049–7191
    _recover_unfinished_install_tasks / _install_group_members / _group_install_lead
    _post_process_group_key / _post_process_backoff_active / _record_post_process_failure
    _clear_post_process_failure / _give_up_post_process / _maybe_schedule_group_post_process

    # 4) 后台后处理任务调度（post-process scheduling）—— S0 7497–7549
    _schedule_post_process_task / _run_post_process_task

    # 5) 安装前环境自检（preflight）—— S0 8129–8195
    _preflight_probe_path / preflight_install
```

**行数预算**：方法体 995 行 + 4 个装饰器行 + 方法间空行（物理块 1,019）+ 文件头 13 + import ≈48 + 常量 ≈8 + 类声明/分节注释 ≈12 ≈ **1,080–1,120 行**（`<1500` ✅）。

### 3.2 `py_modules/install_post_flow.py`（`InstallPostFlowMixin`）

**文件头 docstring：**

```python
"""安装收尾（下载完成 → 解压 → 注册 Steam/模拟器）编排。

从 tianyi_service.TianyiService 拆出的安装域后半（P0 渐进拆分，阶段 2A-2）：
- 安装目录锁与安装根目录解析；
- 下载收尾主流程（按安装目录串行、分卷/多包合并、归档校验失败重下）；
- staging 解压/合并与可执行文件定位；
- Steam 快捷方式与模拟器注册（含 3DS CIA 自动安装）。

只依赖 self.<状态> 与 service_common 的纯函数；不反向导入 tianyi_service，
跨文件协作（install_flow）一律 self.xxx()，不 import 其它 *_flow 模块。
"""
```

**导入清单（精确）：**

```python
from __future__ import annotations

import asyncio
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import config
from archive_bundle import build_bundle_index, looks_like_multi_volume_name
from baidu_client import delete_baidu_home_file
from baidu_openapi_client import delete_baidu_openapi_transfer_file
from emulator_manager import (
    create_launch_wrapper,
    emulator_name_for_platform,
    ensure_emulator,
    find_rom_file,
    get_spec,
)
from emulator_setup import setup_emulator
from service_common import (
    ArchiveRepairScheduled,
    InstallRetryable,
    _disk_free_bytes,
    _format_size_bytes,
    _is_within_dir,
    _now_wall_ts,
    _redact_text,
    _safe_int,
)
from seven_zip_manager import SevenZipError
from steam_shortcuts import add_or_update_tianyi_shortcut
from tianyi_store import TianyiInstalledGame, TianyiTaskRecord
```

> 导入来源对照（S0 行号）：
> `build_bundle_index` / `looks_like_multi_volume_name`（`:54`）、`delete_baidu_home_file`（`:57`）、`delete_baidu_openapi_transfer_file`（`:65`）、`create_launch_wrapper` / `ensure_emulator` / `find_rom_file` / `get_spec` / `emulator_name_for_platform`（`:78`）、`setup_emulator`（`:77`）、`SevenZipError`（`:117`）、`add_or_update_tianyi_shortcut`（`:118`）、`TianyiInstalledGame`（`:142`）；`_is_within_dir` **已在 `service_common.py`（1D 迁出）**，直接 import；其它 helper/异常见 §3.3。
> `_task_to_view` / `_task_local_path` 等**不归本文件**；`TianyiTaskRecord` 只出现在类型注解（`from __future__ import annotations`），`TianyiInstalledGame` 在 `_finalize_group_install` 中**实例化**，两者随 import 一并给出即可（成本为零，避免静态检查 F821 争议）。

**常量块：**

```python
# 解压前的最低剩余空间系数：压缩包之外还要留一点余量。
EXTRACT_FREE_SPACE_MARGIN = 1.05     # S0 :173

ARCHIVE_SUFFIXES = {                 # S0 :224（原位 13 行，逐行原样搬运）
    ".zip", ".tar", ".tgz", ".tar.gz", ".tbz", ".tbz2",
    ".tar.bz2", ".txz", ".tar.xz", ".7z", ".rar",
}
```

> 注意 `ARCHIVE_SUFFIXES` 是 **set**，测试/代码只读；放本文件（实际使用点 `_is_archive_file`）符合 REFACTOR_PLAN §3.5「常量定义在实际使用它的模块」。

**类与方法顺序（5 个分节，对应 §2.2 的连续块）：**

```python
class InstallPostFlowMixin:
    """安装收尾编排；由 TianyiService 继承。"""

    # 1) 安装锁 / 根目录 / 收尾主流程
    _install_lock_for / _resolve_install_root / _post_process_completed_task

    # 2) 收尾清理 / 等待收尾 / 归档预检与重下
    _cleanup_baidu_transfer_files / _quarantine_stale_aria2_sidecars / _wait_payload_settled
    _precheck_archive_payload / _schedule_archive_repair / _install_payload

    # 3) 分组收尾 + Steam / 模拟器注册
    _compute_group_size_bytes / _finalize_group_install / _resolve_install_target_dir
    _auto_register_task_to_steam / _auto_register_emulator_to_steam / _derive_display_title_for_steam

    # 4) 可执行文件定位（declared exe / leaf name / first candidate / sanitize）
    _find_declared_executable / _resolve_installed_executable_path / _find_path_by_leaf_name
    _find_first_executable_candidate / _sanitize_path_segment

    # 5) 解压 / 合并 staging（archive → staging → target）
    _is_archive_file / _safe_extract_tar / _assert_staging_safe / _extract_archive_to_dir
    _merge_extracted_content / _merge_path
```

**行数预算**：方法体 1,043 + 装饰器 1 + 方法间空行（物理块 1,069）+ 文件头 13 + import ≈46 + 常量 ≈17 + 类声明/分节注释 ≈12 ≈ **1,140–1,180 行**（`<1500` ✅）。

### 3.3 硬前置：`service_common.py` 补齐（commit 1 / 2A-0）

工作区 S1 的 `service_common.py` 只有 `_safe_int` / `_is_within_dir` / `_launch_external`；安装域还缺下列 **16 个符号**。**必须在 commit 1 迁入**（否则新模块只能反向 import 主模块或复制实现，两者都禁止）。

| # | 符号 | S0 行（HEAD） | S1 行（工作区） | 依赖 | 备注 |
| --- | --- | --- | --- | --- | --- |
| 1 | `_describe_exception` | 153–157 | 143–147 | 无 | 纯函数 |
| 2 | `_now_wall_ts` | 281–283 | 269–271 | `time` | 纯函数 |
| 3 | `_TIANYI_SHARE_HOSTS` | 286 | 274 | 无 | 私有 set |
| 4 | `_is_tianyi_share_url` | 289–302 | 277–290 | `urlparse` | 纯函数 |
| 5 | `_BAIDU_SHARE_HOSTS` | 305 | 293 | 无 | 私有 set |
| 6 | `_is_baidu_share_url` | 308–316 | 296–304 | `urlparse` | 纯函数 |
| 7 | `_share_provider` | 319–324 | 307–312 | 4/6 | 纯函数 |
| 8 | `ArchiveRepairScheduled` | 327–328 | 315–316 | `RuntimeError` | 异常类（**必须唯一实现**，`except` 同一对象） |
| 9 | `InstallRetryable` | 331–332 | 319–320 | `RuntimeError` | 同上 |
| 10 | `_dir_size_bytes` | 335–350 | 323–338 | `os` | 纯函数 |
| 11 | `_format_size_bytes` | 373–384 | 341–352 | 无 | 纯函数 |
| 12 | `_disk_free_bytes` | 413–420 | 381–388 | `os`/`shutil` | 纯函数 |
| 13 | `_task_to_view` | 423–445 | 391–413 | `typing`；**注解 `TianyiTaskRecord`** | 需**唯一允许的文本改动**：`def _task_to_view(task: Any) -> Dict[str, Any]`（service_common 不 import `py_modules` 模块，见 REFACTOR_PLAN §3.2/§5.1；或退而用 `TYPE_CHECKING` 导注解，二者择一，本计划推荐 `Any`） |
| 14 | `_is_terminal` | 448–450 | 416–418 | 无 | 纯函数 |
| 15 | `_REDACT_PATTERN` | 482–484 | 450–452 | `re` | 模块私有 |
| 16 | `_redact_text` | 497–503 | 465–471 | `_REDACT_PATTERN`/`os` | 纯函数（`tianyi_http.py:15` 契约，见 §4.1） |

`service_common.py` 需新增的 import：`import re`、`import time`、`from urllib.parse import urlparse`（`os`/`shutil` 已在，`typing.Any/Dict` 已在/补齐）。

**执行方式（commit 1，零行为变更）：**

1. 把上表 16 个符号从 `tianyi_service.py` 模块级区**原样搬迁**到 `service_common.py`（保持 docstring/注释，`_task_to_view` 注解改 `Any`）。
2. `tianyi_service.py` 顶部把 `from service_common import _is_within_dir, _launch_external, _safe_int` 扩展为多行 import（§4.1 清单），**删除**主文件中的 16 个旧定义。
3. 此时主文件剩余方法仍解析这些 helper（= 新 import 的同一函数对象），**测试零改动应全绿**（与 §8.3 基线失败集合一致）。
4. 校验：`python -c "import service_common as s; [getattr(s, n) for n in (...)]"`；定向 257 例重跑。

> 若其它并行任务已把部分 helper 迁入 `service_common`（很可能），**已存在的跳过**，只补缺；`_is_within_dir` 已由 1D 迁出，不要重复定义。

### 3.4 常量归属汇总

| 常量 | S0 行 | 归宿 | 主文件是否 re-export |
| --- | --- | --- | --- |
| `POST_PROCESS_MAX_ATTEMPTS` | 171 | `install_flow.py` | **是**（`tests/test_backend_fixes.py:34` 直接 `from tianyi_service import ...`） |
| `INSTALL_SPACE_ESTIMATE_FACTOR` | 175 | `install_flow.py` | 否（无外部引用） |
| `PREFLIGHT_MIN_FREE_BYTES` | 177 | `install_flow.py` | **是**（`tests/test_install_reliability.py:13`） |
| `BATCH_INSTALL_MAX_GAMES` | 279 | `install_flow.py` | **是**（`tests/test_batch_install.py:11`） |
| `EXTRACT_FREE_SPACE_MARGIN` | 173 | `install_post_flow.py` | 否 |
| `ARCHIVE_SUFFIXES` | 224 | `install_post_flow.py` | 否 |

> 这 6 个常量**只被搬走的方法使用**（kept=0，实测），因此可以安全搬走；主文件删常量定义 + 从新模块 import 3 个测试用到的名字即可保持 import 契约。

### 3.5 方法体零改动约束

- 53 个方法体**逐字复制**（含 docstring / 注释 / 空行风格），仅缩进上下文不变（类体内缩进一致，无需 re-indent）；
- 唯一允许的非搬移文本改动：`service_common._task_to_view` 的类型注解 `TianyiTaskRecord` → `Any`（§3.3）；
- 不改任何 `await` / 异常 / 日志文案 / 返回字段 / 状态字段；**不修 bug、不做格式化、不重命名**。

---

## 4. `tianyi_service.py` 改动（精确）

### 4.1 import 面

**(a) 新增 2 组 import**（放在 `from community_flow import ...` / mods 三行之后，保持现有排序风格）：

```python
from install_flow import (
    BATCH_INSTALL_MAX_GAMES,
    INSTALL_SPACE_ESTIMATE_FACTOR,
    InstallFlowMixin,
    POST_PROCESS_MAX_ATTEMPTS,
    PREFLIGHT_MIN_FREE_BYTES,
)
from install_post_flow import ARCHIVE_SUFFIXES, EXTRACT_FREE_SPACE_MARGIN, InstallPostFlowMixin
```

**(b) 扩展 `service_common` import（S1 `:54`，单行改多行）—— re-export 面必须保留：**

```python
from service_common import (
    ArchiveRepairScheduled,      # 兼容：S0 曾可从 tianyi_service 导入（当前无外部引用，保留更稳）
    InstallRetryable,            # 同上
    _describe_exception,         # 主类保留方法仍在用 + tests/test_diagnostics.py:141
    _dir_size_bytes,             # scan_installed_games 仍在用
    _disk_free_bytes,            # 兼容保留（新 mixin 用）
    _format_size_bytes,          # 主类保留方法仍在用
    _is_baidu_share_url,         # 兼容保留（_share_provider 的依赖）
    _is_terminal,                # 主类保留方法仍在用
    _is_tianyi_share_url,        # tests/test_service_safety.py:28/44 直接引用
    _is_within_dir,              # 1D 已迁出 + tests/test_install_pipeline.py:21
    _launch_external,            # 已迁出；tests 仍 patch svc_module._launch_external
    _now_wall_ts,                # 主类保留方法大量使用
    _redact_text,                # 主类保留方法 + tianyi_http.py 契约
    _safe_int,                   # 已有
    _share_provider,             # tests/test_baidu_integration.py:38-41 直接引用
    _task_to_view,               # 主类保留方法仍在用
)
```

> 说明：主类中保留的方法会解析到这些 import 的**同一函数对象**，因此 `tests/` 对 `svc_module.<helper>` 的既有 patch 行为不变（实测这些 helper 目前**没有被任何测试 patch**，只有 `_redact_text` / `_describe_exception` / `_share_provider` / `_is_tianyi_share_url` 被直接调用）。ruff 对主文件未开 `F401`（`pyproject.toml` select `E9,F63,F7,F82`），保留未用 import 不报错；如后续开启按 §4.6 备注处理。

**(c) 现有 leaf import：保守方案——一律不删、不重排。** 理由：
- `from tianyi_client import ... resolve_share` / `from emulator_setup import setup_emulator` / `from steam_shortcuts import remove_tianyi_shortcut` 在搬迁后变成"仅搬走方法使用"，但保留可避免误删仍被其它方法使用的兄弟名字；且测试迁移期可回滚；
- 若后续做独立 import 清理（**非本 PR**），可删的只有：`resolve_share`、`setup_emulator`、`remove_tianyi_shortcut`、`find_compatdata_dirs`（keep 用户实测为 0，见 §5.1 数据）。

### 4.2 删除常量（6 处，S0/S1 行号见 §3.4）

- `POST_PROCESS_MAX_ATTEMPTS`（S0 171 / S1 159）及其上方 2 行注释 → 搬入 `install_flow.py`；
- `EXTRACT_FREE_SPACE_MARGIN`（S0 173 / S1 161）及其上方 1 行注释 → `install_post_flow.py`；
- `INSTALL_SPACE_ESTIMATE_FACTOR`（S0 175 / S1 163）及其上方 1 行注释 → `install_flow.py`；
- `PREFLIGHT_MIN_FREE_BYTES`（S0 177 / S1 165）及其上方 1 行注释 → `install_flow.py`；
- `ARCHIVE_SUFFIXES` 整块（S0 224–236 / S1 212–224）→ `install_post_flow.py`；
- `BATCH_INSTALL_MAX_GAMES`（S0 279 / S1 267）及其上方 1 行注释 → `install_flow.py`。

### 4.3 删除模块级 helper / 异常（16 处，S0/S1 行号见 §3.3 表）

按 §3.3 表逐项搬入 `service_common.py` 后删除主文件定义；`_is_within_dir` **已不在主文件**（1D 已迁出），不要找。删除后主文件模块级顺序保持不变（`_describe_exception` 位置由 import 顶替即可，行号自然收敛）。

### 4.4 删除 53 个方法（6 个物理块；按行号**从大到小**执行）

| 块 | 内容 | S0 删除区间 | S1 删除区间（参考） | 物理行数 | 删除后边界（前方法 → 后方法） |
| --- | --- | --- | --- | --- | --- |
| F | `install_post_flow` 26 方法（连续块） | `10525–11593` | `10051–11119` | **1,069** | `export_diagnostics_to_downloads`（S0 end 10523 / S1 end 10049）→ `_set_qr_login_state`（S0 11595 / S1 11121） |
| E | 预检 2 方法（`_preflight_probe_path` 含 `@staticmethod` 行） | `8128–8195` | `8096–8163` | **68** | `verify_installed_game`（S0 end 8126 / S1 end 8094）→ `installed_health_report`（S0 8197 / S1 8165） |
| D | 后处理调度 2 方法 | `7497–7549` | `7465–7517` | **53** | `_refresh_tasks_locked`（S0 end 7495 / S1 end 7463）→ `pause_task`（S0 7551 / S1 7519） |
| C | 分组恢复 9 方法 | `7049–7191` | `7017–7159` | **143** | `clear_steam_restart_pending`（S0 end 7047 / S1 end 7015）→ `_try_recover_task`（S0 7193 / S1 7161） |
| B | 安装入口/计划/建任务 9 方法 | `6444–6980` | `6412–6948` | **537** | `update_settings`（S0 end 6442 / S1 end 6410）→ `_tasks_persist_signature`（S0 6982 / S1 6950） |
| A | 卸载 5 方法 | `6163–6381` | `6131–6349` | **219** | `_run_cloud_save_upload_task`（S0 end 6161 / S1 end 6129）→ `update_settings`（S0 6383 / S1 6351） |

- 每块区间 = 首方法 `def` 行（有装饰器时含装饰器上一行）→ 末方法末行；删除后保持"方法间恰好 1 个空行"（块尾空行归入删除区间，避免留下双空行/三空行）。
- 合计删除 = 1,069 + 68 + 53 + 143 + 537 + 219 = **2,089 行**（含 4 个装饰器行与块内空行）。
- 边界自检：直接看 §1.3 脚本末尾的 `BLOCK ... prev=... next=... physical_span=...` 输出——6 行应与本表"删除后边界"和"物理行数"逐一吻合。**不要**用 PowerShell `Select-String -LineNumber` 核对（PS 5.1 对 UTF-8 中文行会给出错误行号）。

### 4.5 类声明（MRO）

- S1 现状：`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin):`
- 改为：`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin, InstallFlowMixin, InstallPostFlowMixin):`
- **追加到末尾**（与 1D 落法一致、最小 diff）。实测 53 个方法名与现有全部 mixin / 主类保留方法**无重名**（AST 检查：53/53 唯一），因此 MRO 顺序不影响行为。
- 若执行时 `CommunityFlowMixin` 尚未合入（工作树被回退等），则追加为 `..., ModProfileFlowMixin, InstallFlowMixin, InstallPostFlowMixin)`，以执行时实际成员为准。

### 4.6 明确不改的东西

- `__init__`（S0 `:517–652` / S1 `:517–652` 不变）与任何实例状态、锁；53 方法用到的 14 个属性全部已初始化（`_install_locks` / `_lock` / `_post_process_jobs` / `_post_process_failures` / `_readd_attempts` / `_refresh_lock` / `_playtime_lock` / `_playtime_sessions` / `aria2` / `seven_zip` / `store` / `catalog` / `plugin` / `plugin_dir`）——**不新增/不删除任何状态**（REFACTOR_PLAN §3.3）；
- `main.py`、`py_modules/tianyi_http.py`、`py_modules/__init__.py`、`plugin.json`：**零 diff**（RPC / HTTP 契约面，§5.5）；
- `state.json` / 任务记录字段 / 安装目录结构 / Steam 快捷方式格式：**零格式变化**；
- 其它 `*_flow.py`、`service_common.py` 中已由并行任务迁入的 helper、`tests/` 中 §6 未列出的文件；
- 不修 bug、不改日志文案、不做格式化（纯搬迁）。

### 4.7 推荐操作顺序（每个 commit 内"先接线、后删除"）

1. 新建目标文件，**只写文件头 + import + 常量 + `class XxxMixin:` 空壳**；
2. 主文件顶部加 import、类基类末尾加 mixin（此时主类仍有全部方法副本，类体定义优先，行为**零变化**）；
3. 冒烟导入 + 定向测试（应与基线一致）；
4. 把方法逐块填入新文件（先填后删 / 也可直接复制后删主类，二者等价）；
5. 删除主文件对应块（降序，§4.4）；
6. 迁移对应测试 patch 目标（§6.1），跑定向测试；
7. 跑 §8 全量 + 结构校验 → commit。

---

## 5. 依赖关系

### 5.1 跨 mixin 出边（callee 不随本域搬迁；`self.` 合法，本 PR 不改调用点）

> "S1 时点归属" = 若该域尚未被其它并行任务拆走，则仍在主类；若已拆，则自动解析到对应 mixin。**本 PR 不依赖拆分顺序**。

| callee | 被本域哪些方法调用 | S1 时点归属（阶段 4/3 计划） |
| --- | --- | --- |
| `_find_installed_record` | `preview_uninstall`、`uninstall_installed_game`、`_uninstall_installed_game_impl`、`_finalize_group_install` | installed 域（阶段 4，`InstalledFlowMixin`） |
| `_can_remove_install_path` | `_uninstall_installed_game_impl` | installed 域 |
| `_build_installed_summary` | `_uninstall_installed_game_impl` | installed 域 |
| `_remove_installed_record_in_memory` | `_uninstall_installed_game_impl` | installed 域 |
| `_installed_record_session_key` | `_uninstall_installed_game_impl` | playtime 域（阶段 4） |
| `_invalidate_panel_cache` | `_uninstall_installed_game_impl`、`start_install`、`_post_process_completed_task`、`_finalize_group_install` | panel 域（阶段 3B，最后拆） |
| `refresh_tasks` | `start_install` | tasks 域（阶段 4A） |
| `_find_task` | `_run_post_process_task` | tasks 域 |
| `_task_local_path` | `_post_process_completed_task`、`_install_payload`、`_compute_group_size_bytes`、`_finalize_group_install` | tasks 域 |
| `_file_matches_expected_size` | `_install_payload` | tasks 域 |
| `_quarantine_download_file` | `_schedule_archive_repair` | tasks 域 |
| `_readd_task_download` | `_schedule_archive_repair` | tasks 域（**反向也调用本域 `_fetch_baidu_*`，见 §5.2**） |
| `apply_saved_download_speed_limit` | `_create_tasks_from_plan` | tasks 域 |
| `_ensure_baidu_openapi_access_token` | `_build_install_plan`、`_fetch_baidu_direct_url`、`_cleanup_baidu_transfer_files` | login 域（阶段 3A） |
| `check_login_state` | `_build_install_plan` | login 域 |
| `_profile_install_launch_options` | `_auto_register_task_to_steam`、`_auto_register_emulator_to_steam` | profiles 域（阶段 4D） |
| `_profile_install_overrides` | `_auto_register_task_to_steam`、`_auto_register_emulator_to_steam` | profiles 域 |
| `_profile_install_proton_tool` | `_auto_register_task_to_steam` | profiles 域 |
| `resolve_catalog_cover` | `_auto_register_task_to_steam`、`_auto_register_emulator_to_steam` | covers 域（阶段 3C） |

> 另：本域内部跨文件调用 4 条（§5.3），**不出现**对 `TianyiService.` 的类限定引用（实测 0）。

### 5.2 跨域入边（不搬的方法 → 本域方法；14 条）

| callee（本域） | 调用方（S1 仍在主类） | 说明 |
| --- | --- | --- |
| `start_install` | `reinstall_installed_game`、`retry_task_with_fallback` | installed / tasks 域复用安装入口 |
| `_recover_unfinished_install_tasks` | `initialize` | 启动恢复未完成安装 |
| `_maybe_schedule_group_post_process` | `maintenance_tick`、`_refresh_tasks_locked`、`retry_task` | 主循环/任务刷新调度收尾 |
| `_clear_post_process_failure` | `retry_task` | 手动重试清退避计数 |
| `_resolve_record_app_id` | `launch_installed_game` | 启动时解析 Steam appid |
| `_find_declared_executable` | `_find_scanned_executable` | 扫描已安装游戏复用 exe 定位 |
| `_derive_display_title_for_steam` | `scan_installed_games`、`repair_installed_game`、`_create_local_import_shortcut` | 标题归一化复用 |
| `_fetch_baidu_web_direct_url` | `_readd_task_download` | 任务重下复用百度直链 |
| `_fetch_baidu_direct_url` | `_readd_task_download` | 同上（OpenAPI） |

> 这些调用全部经 `self.`，搬迁后 MRO 解析不变；阶段 4 拆 tasks/installed 时同样无需改调用点（REFACTOR_PLAN §2.1 已指出"必须排在 tasks 之前拆"——本 PR 先拆 install 正是该顺序）。

### 5.3 两个新文件之间（4 条边，全部 `self.`，**禁止跨文件 import**）

| 方向 | callee | 调用方（同方向） |
| --- | --- | --- |
| `install_flow` → `install_post_flow` | `_install_lock_for` | `uninstall_installed_game` |
| `install_flow` → `install_post_flow` | `_post_process_completed_task` | `_run_post_process_task` |
| `install_post_flow` → `install_flow` | `_group_install_lead` | `_post_process_completed_task` |
| `install_post_flow` → `install_flow` | `_install_group_members` | `_post_process_completed_task` |

> 双向依赖是**可接受**的：两个 mixin 都由 `TianyiService` 继承，`self.xxx()` 在 MRO 上解析；只要两个文件都只 import `service_common` / 叶子模块即可（REFACTOR_PLAN §3.2）。**不要**为了"消除反向依赖"把 `_group_install_lead`/`_install_group_members` 挪进 `install_post_flow`——那会偏离 §6.1 的方法归属并与 tasks 域调用方（§5.2）产生新的边界问题。

### 5.4 叶子模块 / 模块对象依赖

| 模块对象 | install_flow | install_post_flow | 说明 |
| --- | --- | --- | --- |
| `config` | ✅ | ✅ | 模块对象必须是同一份；`tests` 的 `monkeypatch.setattr(config, ...)` 全局生效 |
| `asyncio` / `os` / `time` | ✅ | ✅ | 标准库模块对象 |
| `shutil` / `subprocess` / `tarfile` / `tempfile` / `re` / `uuid` | `shutil`、`uuid` | 全部 | `install_post_flow` 需要 `subprocess`（3DS CIA）、`tarfile`（tar 解压）、`tempfile`（staging）、`re`（标题/appid） |
| `Path`（`pathlib`） | — | ✅ | `_auto_register_emulator_to_steam` 使用 |

> **模块对象 patch 不迁移**（同一 Python 模块对象）：`svc_module.os`、`svc_module.shutil`、`svc_module.subprocess`、`svc_module.tempfile`、`svc_module.aiohttp` 等（REFACTOR_PLAN §3.5 规则 3）。但**函数名 patch 必须按 §6.1 迁移**（`svc_module.fetch_download_url` 这类解析到"所在模块 globals"）。

### 5.5 外部契约面（零改动）

| 契约 | 调用点 | 验证 |
| --- | --- | --- |
| Decky RPC → 服务方法 | `main.py`：`prepare_install` :879、`start_install` :896、`batch_install_games` :916、`uninstall_installed_game` :1004、`preflight_install` :1067、`preview_uninstall` :1120 | `git diff --name-only -- main.py` 为空；契约测试断言方法可解析 |
| 本地 HTTP → 服务方法 | `py_modules/tianyi_http.py`：`uninstall_installed_game` :402、`start_install` :651/:694、`prepare_install` :673 | `git diff --name-only -- py_modules/tianyi_http.py` 为空 |
| 模块级 import 面 | `from tianyi_service import TianyiService, TianyiInstalledGame, _is_within_dir, PREFLIGHT_MIN_FREE_BYTES, BATCH_INSTALL_MAX_GAMES, POST_PROCESS_MAX_ATTEMPTS, _describe_exception, _redact_text ...` | §4.1 re-export 清单保持可导入 |

---

## 6. 测试改动（唯一允许改的测试面）

### 6.1 必须迁移的模块级 patch 目标（32 行 / 7 文件）

> 规则：方法体解析模块级名字用的是**方法所在模块的 globals**（REFACTOR_PLAN §3.5）。下表"新目标"= 该方法体实际所在模块。
> 每个迁移文件需在顶部加 `import install_flow` / `import install_post_flow`（写法参照 1D 在 `tests/test_shared_profiles.py` 顶部加的 `import community_flow`）。

| # | 文件:行 | 现状 | 迁移为 | 被测试方法（为何迁） |
| --- | --- | --- | --- | --- |
| 1 | [`tests/sim/support.py:169`](../tests/sim/support.py) | `monkeypatch.setattr(svc_module, "add_or_update_tianyi_shortcut", _shortcut)` | `install_post_flow`（**保留** `svc_module` 一行） | sim 全量：收尾注册走 `_auto_register_*`（post） |
| 2 | [`tests/sim/support.py:170`](../tests/sim/support.py) | `monkeypatch.setattr(svc_module, "fetch_access_token", _token)` | `install_flow`（**保留** `svc_module` 一行） | 建任务走 `_create_tasks_from_plan`（flow）；重下走 `_readd_task_download`（主类） |
| 3 | [`tests/sim/support.py:171`](../tests/sim/support.py) | `monkeypatch.setattr(svc_module, "fetch_download_url", _url)` | `install_flow`（**保留** `svc_module` 一行） | 同上 |
| 4 | [`tests/sim/test_install_sim.py:67`](../tests/sim/test_install_sim.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | `_run_post_process_task` → `_auto_register_*` |
| 5 | [`tests/sim/test_install_sim.py:76`](../tests/sim/test_install_sim.py) | `svc_module.fetch_access_token` | `install_flow` | `_create_tasks_from_plan` |
| 6 | [`tests/sim/test_install_sim.py:77`](../tests/sim/test_install_sim.py) | `svc_module.fetch_download_url` | `install_flow` | 同上 |
| 7 | [`tests/sim/test_install_sim.py:211`](../tests/sim/test_install_sim.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | `_run_post_process_task`（重启恢复） |
| 8 | [`tests/sim/test_install_sim.py:213`](../tests/sim/test_install_sim.py) | `"tianyi_service.add_or_update_tianyi_shortcut"`（字符串） | `"install_post_flow.add_or_update_tianyi_shortcut"` | 同上（该行与 :211 重复打桩，迁移后保留两处一致即可） |
| 9 | [`tests/test_backend_fixes.py:74`](../tests/test_backend_fixes.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow`（**保留** `svc_module` 一行） | fixture 服务维护/收尾路径 |
| 10 | [`tests/test_backend_fixes.py:75`](../tests/test_backend_fixes.py) | `svc_module.remove_tianyi_shortcut` | `install_flow` | 卸载走 `_uninstall_installed_game_impl` |
| 11 | [`tests/test_backend_fixes.py:343`](../tests/test_backend_fixes.py) | `svc_module.remove_tianyi_shortcut` | `install_flow` | `test_uninstall_completes_when_record_pruned_concurrently` |
| 12 | [`tests/test_emulator.py:126`](../tests/test_emulator.py) | `svc_module.resolve_share` | `install_flow` | `_build_install_plan` |
| 13 | [`tests/test_emulator.py:127`](../tests/test_emulator.py) | `svc_module.emulator_status`（`monkeypatch.setattr(` 多行调用，名字在 :128） | `install_flow` | 同上 |
| 14 | [`tests/test_emulator.py:153`](../tests/test_emulator.py) | `svc_module.resolve_share` | `install_flow` | `_build_install_plan` |
| 15 | [`tests/test_emulator.py:154`](../tests/test_emulator.py) | `svc_module.emulator_status`（多行调用，名字在 :155） | `install_flow` | 同上 |
| 16 | [`tests/test_emulator.py:322`](../tests/test_emulator.py) | `svc_module.resolve_share` | `install_flow` | `_build_install_plan` |
| 17 | [`tests/test_emulator.py:323`](../tests/test_emulator.py) | `svc_module.emulator_status`（多行调用，名字在 :324） | `install_flow` | 同上 |
| 18 | [`tests/test_emulator.py:215`](../tests/test_emulator.py) | `svc_module.ensure_emulator` | `install_post_flow` | `_auto_register_task_to_steam` |
| 19 | [`tests/test_emulator.py:216`](../tests/test_emulator.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | 同上 |
| 20 | [`tests/test_emulator.py:762`](../tests/test_emulator.py) | `"tianyi_service.ensure_emulator"`（字符串） | `"install_post_flow.ensure_emulator"` | `_auto_register_emulator_to_steam` |
| 21 | [`tests/test_baidu_integration.py:99`](../tests/test_baidu_integration.py) | `svc.resolve_baidu_openapi_share_url` | `install_flow` | `_build_install_plan`（百度 OpenAPI 计划） |
| 22 | [`tests/test_baidu_integration.py:195`](../tests/test_baidu_integration.py) | `svc.resolve_baidu_share` | `install_flow` | `_build_install_plan`（百度网页 cookie 计划） |
| 23 | [`tests/test_game_profiles.py:780`](../tests/test_game_profiles.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | `_auto_register_task_to_steam`（PC 自动套用 profile） |
| 24 | [`tests/test_game_profiles.py:808`](../tests/test_game_profiles.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | 同上 |
| 25 | [`tests/test_game_profiles.py:857`](../tests/test_game_profiles.py) | `svc_module.find_rom_file` | `install_post_flow` | `_auto_register_emulator_to_steam` |
| 26 | [`tests/test_game_profiles.py:858`](../tests/test_game_profiles.py) | `svc_module.ensure_emulator` | `install_post_flow` | 同上 |
| 27 | [`tests/test_game_profiles.py:859`](../tests/test_game_profiles.py) | `svc_module.setup_emulator` | `install_post_flow` | 同上 |
| 28 | [`tests/test_game_profiles.py:860`](../tests/test_game_profiles.py) | `svc_module.create_launch_wrapper` | `install_post_flow` | 同上 |
| 29 | [`tests/test_game_profiles.py:861`](../tests/test_game_profiles.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | 同上 |
| 30 | [`tests/test_install_pipeline.py:55`](../tests/test_install_pipeline.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow`（**保留** `svc_module` 一行） | fixture 收尾路径；同文件 scan 测试在 :912 另行 patch 主类 |
| 31 | [`tests/test_install_pipeline.py:235`](../tests/test_install_pipeline.py) | `svc_module.add_or_update_tianyi_shortcut` | `install_post_flow` | 分组收尾注册 |
| 32 | [`tests/test_install_pipeline.py:681`](../tests/test_install_pipeline.py) | `svc_module.remove_tianyi_shortcut`（多行 setattr，名字在 :682） | `install_flow` | 卸载实现 |

> 汇总：共 **32 行**。`install_flow` 目标 15 行（#2/3/5/6/10/11/12/13/14/15/16/17/21/22/32）；`install_post_flow` 目标 17 行（#1/4/7/8/9/18/19/20/23/24/25/26/27/28/29/30/31）。**"保留 svc_module 一行"的行**：#1/2/3/9/30 迁移后同一 stub 同时打两个模块（共 +5 行），因为对应 fixture 同时服务搬走与未搬走方法。实际新增 import 行：7 个测试文件各 +1~2 行（`import install_flow` / `import install_post_flow`）。

### 6.2 看起来相关、但**不要**迁移的 patch 点（逐条已核实，防误改）

| 位置 | 为什么不需要迁移 |
| --- | --- |
| [`tests/test_install_pipeline.py:392/393`](../tests/test_install_pipeline.py) `fetch_access_token`/`fetch_download_url` | 被测方法是 `refresh_tasks` → `_readd_task_download`（tasks 域，未搬） |
| [`tests/test_install_pipeline.py:601/602/654/655`](../tests/test_install_pipeline.py) 同上 | 走 maintenance/retry → `_readd_task_download`（未搬） |
| [`tests/test_install_pipeline.py:774/811`](../tests/test_install_pipeline.py) `_launch_external` | `launch_installed_game` / `open_installed_folder`（installed 域，未搬） |
| [`tests/test_install_pipeline.py:793`](../tests/test_install_pipeline.py) `resolve_tianyi_shortcut_sync` | `launch_installed_game`（未搬） |
| [`tests/test_install_pipeline.py:869/905/912`](../tests/test_install_pipeline.py) `list_*` / `add_or_update` | `scan_installed_games`（installed 域，未搬） |
| [`tests/test_install_reliability.py:198/214/236/258/281/308`](../tests/test_install_reliability.py) `resolve_tianyi_shortcut_sync` / `add_or_update` | `verify_installed_game` / `repair_installed_game` / `installed_health_report`（installed 域，未搬）；**该文件只需确保 `PREFLIGHT_MIN_FREE_BYTES` 仍可从 tianyi_service 导入** |
| [`tests/test_install_reliability.py:150/182`](../tests/test_install_reliability.py) `svc_module.os.access` / `svc_module.shutil.disk_usage` | patch 的是**模块对象**，同一份 `os`/`shutil`（`preflight_install` 迁走后 `install_flow.shutil is tianyi_service.shutil`） |
| [`tests/test_resume_probe.py:165/166/179/197/214`](../tests/test_resume_probe.py) | `_readd_task_download` / `probe_resume_support`（tasks 域，未搬） |
| [`tests/sim/test_aria2_fault_sim.py:143`](../tests/sim/test_aria2_fault_sim.py) / [`tests/sim/test_sevenzip_sim.py:97`](../tests/sim/test_sevenzip_sim.py) `fetch_download_url` | 走 `refresh_tasks` / `_schedule_archive_repair` → `_readd_task_download`（未搬） |
| [`tests/test_game_profiles.py:495/528/550/571/610/625/676/717/892/905/906/1288/1317/1318`](../tests/test_game_profiles.py) | 被测方法是 `_apply_profile_to_pc/_apply_profile_to_emulator/update_game_profile/reset_game_profile/scan_installed_games`（profiles / installed 域，未搬） |
| [`tests/test_feature_integration.py:75/139-142`](../tests/test_feature_integration.py) | fixture 服务 `import_local_games` / `scan_local_games`（localimport 域，未搬；`_create_local_import_shortcut` 仍在主类） |
| [`tests/test_emulator.py:763`](../tests/test_emulator.py) `tianyi_service.subprocess.run` | patch 模块对象，不迁移 |
| [`tests/test_backend_fixes.py:559`](../tests/test_backend_fixes.py) `svc_module.LocalWebNotReadyError` / [`tests/test_diagnostics.py:27-28`](../tests/test_diagnostics.py) / [`tests/test_shared_profiles.py:711`](../tests/test_shared_profiles.py) | 属其它域（1A/1C/1D）兼容面，本 PR 不动 |
| 所有 `monkeypatch.setattr(service, "...")`（实例属性，如 `_wait_payload_settled`、`resolve_catalog_cover`、`_post_process_completed_task`、`_readd_task_download`） | 实例属性查找优先于类方法，**不迁移**（REFACTOR_PLAN §3.5 规则 4） |

### 6.3 契约测试新增 / 扩展

1. **新建 `tests/test_install_flow_mixin.py`**（仿 [`tests/test_mods_flow_mixin.py`](../tests/test_mods_flow_mixin.py)，纯 AST/属性断言，不实例化、不联网，约 90–120 行）：
   - `issubclass(TianyiService, InstallFlowMixin)`、`issubclass(TianyiService, InstallPostFlowMixin)` 且均在 MRO；
   - 53 个方法名都能 `callable(getattr(TianyiService, name, None))`；
   - AST：`install_flow.InstallFlowMixin` 恰好定义 27 个方法、`install_post_flow.InstallPostFlowMixin` 恰好定义 26 个；两者**互不重名**；`tianyi_service.TianyiService` **不再定义**这 53 个名字（防两份实现漂移）；
   - AST：两个新文件不 import `tianyi_service`、不含 `TianyiService.` / `isinstance(self, TianyiService)`；
   - 常量归属：`install_flow.BATCH_INSTALL_MAX_GAMES == 20`、`install_flow.PREFLIGHT_MIN_FREE_BYTES == 512*1024*1024`、`install_flow.POST_PROCESS_MAX_ATTEMPTS == 5`、`install_post_flow.ARCHIVE_SUFFIXES` 含 `.7z`/`.rar`/`.tar.xz`，且 `tianyi_service.BATCH_INSTALL_MAX_GAMES == install_flow.BATCH_INSTALL_MAX_GAMES`（re-export 值一致）；
   - 模块对象同一性：`install_flow.config is config`、`install_post_flow.asyncio is asyncio`（防某天误改为 `from x import ...` 值拷贝导致测试 patch 失效）；
   - 体量预算：两个新文件 `< 1500` 行；`tianyi_service.py` 行数比执行前 `N0` 至少少 2,000 行。
2. **扩展 [`tests/test_service_contract.py`](../tests/test_service_contract.py)**（该文件由并行任务在工作树新建，**按它合入后的实际结构追加，不要重写**）：
   - `FLOW_MODULES` 增加 `"install_flow.py": "InstallFlowMixin"`、`"install_post_flow.py": "InstallPostFlowMixin"`；
   - `CORE_MIXINS` 元组增加 `InstallFlowMixin` / `InstallPostFlowMixin`；
   - `SERVICE_METHOD_GROUPS["install"]` 已含入口方法，可追加 `"post_process_completed": ("_post_process_completed_task",)` 之类的内部方法组（可选）；
   - 若该文件届时含 `LINE_BUDGET_RATCHET`，把主文件预算下调到执行后实测值（不要把本 PR 的绝对行数写死，避免与并行域行数互相拉扯）。
   - **并发写冲突规避**：若另一个 agent 正在编辑该文件，优先只追加 2 行 `FLOW_MODULES` + 2 个 mixin 到 `CORE_MIXINS`；冲突时改为把这两处断言放进新建的 `tests/test_install_flow_mixin.py`，不阻塞本 PR。

---

## 7. 逻辑提交顺序（同一 PR，4 个逻辑 commit；每个 commit 自带可绿测试）

> 允许的改动文件白名单：`py_modules/service_common.py`、`py_modules/tianyi_service.py`、`py_modules/install_flow.py`（新）、`py_modules/install_post_flow.py`（新）、`tests/test_install_flow_mixin.py`（新）、`tests/test_service_contract.py`（仅追加）、§6.1 的 7 个测试文件、docs/CHANGELOG（§9 第 3 步）。**其它文件零 diff。**

| commit | 内容 | 校验（必须全绿/失败集合不变） |
| --- | --- | --- |
| **commit 1：2A-0 `service_common` 前置** | 按 §3.3 把 16 个符号迁入 `service_common.py`（`_task_to_view` 注解改 `Any`）；`tianyi_service.py` 扩展 `from service_common import ...`（§4.1b）、删除 16 个旧定义；**不动任何方法** | `python -m compileall -q py_modules/tianyi_service.py py_modules/service_common.py`；定向 257 例与基线一致（§8.3）；`test_diagnostics.py:141` / `test_service_safety.py:28,44` / `test_baidu_integration.py:37-41` 仍通过（re-export） |
| **commit 2：2A-1 `install_flow.py`** | ① 新建文件（§3.1 全套）；② 主文件加 `from install_flow import ...` + MRO 追加 `InstallFlowMixin`（先接线）；③ 删除 A/B/C/D/E 五块（§4.4，降序）；④ 迁移 §6.1 中 `install_flow` 目标的 15 行（含 #2/3 行"双打桩"）；⑤ 新建 `tests/test_install_flow_mixin.py`（先只断言 install_flow 相关；post 相关在 commit 3 补齐） | 定向 257 例失败集合 = 基线；`pytest tests/test_install_flow_mixin.py -q`；§10 附录 B 检查 1/2/3 |
| **commit 3：2A-2 `install_post_flow.py`** | ① 新建文件（§3.2）；② 主文件加 import + MRO 追加 `InstallPostFlowMixin`；③ 删除 F 块（§4.4）；④ 迁移 §6.1 中 `install_post_flow` 目标的 17 行；⑤ 补齐 `test_install_flow_mixin.py` 的 post 断言；⑥ 追加 `test_service_contract.py` 两行 | 定向 257 例失败集合 = 基线；两个契约文件全绿；§10 附录 B 全项 |
| **commit 4：2A-3 全量 + 文档** | 全量 `pytest -q`；`collect` 数 = 基线 + 新增契约数；docs 同步（§9）；CHANGELOG 条目；行数 ratchet 下调 | 见 §8.2 / §9 |

- **可回滚性**：4 个 commit 都是纯代码移动，无数据/状态格式变化；`git revert` 任一 commit 即回到上一版；不需要 feature flag。回滚后清 `__pycache__` 并重启插件。
- **不允许**在同一 commit 里混入 bug 修复；发现行为差异先 revert 再定位（REFACTOR_PLAN §12）。

---

## 8. 测试命令与基线

### 8.1 定向命令（拆分前后跑同一组，期望一致）

```powershell
cd F:/app/freedeck/freedeckCY
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
& $py -m pytest tests/test_install_pipeline.py tests/test_install_reliability.py tests/test_batch_install.py tests/test_resume_probe.py tests/test_reinstall.py tests/test_backend_fixes.py tests/test_emulator.py tests/test_executable_name.py tests/test_steam_shortcut_flow.py tests/test_update_install.py tests/sim/test_install_sim.py tests/sim/test_restart_sim.py tests/sim/test_aria2_fault_sim.py tests/sim/test_sevenzip_sim.py tests/test_baidu_integration.py tests/test_game_profiles.py -q
```

- 15 个安装/模拟器文件 collect = **218**（逐文件：31/22/7/10/4/23/73/2/6/4/5/7/8/8/8）；加 `test_game_profiles.py`(39) = **257**。
- 2026-12-07 Windows 实测基线：**233 passed / 24 failed**（16 个来自 218 组 + 8 个 `test_game_profiles`，**全部为 Windows 环境性**，见 §8.3；clean HEAD 归档副本逐条复现，非并发回归）。
- 拆分后要求：**失败集合逐条一致**（Linux/CI 上应 257/257 全绿）。

### 8.2 全量 + collect 基线

```powershell
& $py -m pytest -q
& $py -m pytest -q --collect-only
```

- HEAD v0.38.0 全量 collect = **2,744**（本计划在 clean HEAD 归档副本实测复现）；写作时工作区（含并行任务未提交测试）= **2,853**。
- **以 2A 执行前的实测 `C0` 为准**：拆分后 collect = `C0 + 新增契约测试数`；失败集合与执行前**逐条一致**（Windows 24 个环境失败）或全绿（Linux）。

### 8.3 Windows 已知环境失败（v0.38.0 基线，**不是拆分回归**；生产目标 Linux）

> 验证方式：用 `git archive HEAD` 在仓库外解压一份**干净 HEAD 副本**，同一命令跑出**完全相同**的失败集合（2026-12-07 实测：15 文件组 16 failed / 202 passed；`test_game_profiles` 8 failed / 31 passed）。拆分 PR 不得新增任何失败。

**15 文件组 16 例：**

| 测试 | 原因 |
| --- | --- |
| `test_install_pipeline.py::test_uninstall_preview_and_compatdata_cleanup` | Windows 上 compatdata 目录大小/Home 探测为 0 |
| `test_backend_fixes.py::test_post_process_exception_stays_pending_then_retries` | Windows asyncio 调度时序（retry 计数断言） |
| `test_backend_fixes.py::test_log_handler_rejects_symlink` | Windows 符号链接需要特权 |
| `test_backend_fixes.py::test_aria2_runtime_meta_is_private` | Windows 不保留 `0600`（实测 0666） |
| `test_backend_fixes.py::test_service_initializes_with_corrupt_state` | Windows `0600`/路径语义 |
| `test_emulator.py::test_zip_emulator_extraction` | Windows 权限/解压布局 |
| `test_emulator.py::test_ps1_bios_prepare_and_status` | 依赖 Linux BIOS 目录/权限 |
| `test_emulator.py::test_ps2_bios_prepare` | 同上 |
| `test_emulator.py::test_setup_3ds_deploys_sysdata_zip_tree` | Windows 符号链接/目录权限 |
| `test_steam_shortcut_flow.py::test_add_shortcut_writes_vdf_and_proton` | `_find_steam_root` 依赖 Linux `~/.steam`/`/proc` |
| `test_steam_shortcut_flow.py::test_add_shortcut_is_idempotent` | 同上 |
| `test_steam_shortcut_flow.py::test_remove_shortcut` | 同上 |
| `test_steam_shortcut_flow.py::test_second_add_is_unchanged` | 同上 |
| `test_steam_shortcut_flow.py::test_dedupe_survives_user_edited_launch_options` | 同上 |
| `test_steam_shortcut_flow.py::test_backup_created_before_rewrite` | 同上 + `0600` |
| `sim/test_restart_sim.py::test_restart_migrates_legacy_cloud_backups` | 云备份迁移在 Windows 的权限/符号链接差异 |

**`test_game_profiles.py` 8 例**：`test_store_roundtrip_atomic_permissions`（`0600`）、`test_update_shortcut_launch_*`（3 例，Steam VDF 路径）、`test_remove_and_resolve_still_match_with_args`、`test_add_shortcut_with_args_dedupes_on_token`、`test_get_pc_*`（2 例，Steam 快捷方式匹配）。**本 PR 迁移的 :780/:808/:857-861 行对应 3 个测试不在此失败集合内，迁移后必须仍为 pass。**

### 8.4 静态 / 结构检查

```powershell
# 编译
& $py -m compileall -q main.py py_modules tests
# ruff / mypy 若本机 .venv 可用（CI 同款）
# ruff check .
# python -m mypy
# 结构断言（见附录 B）
```

---

## 9. 验收标准（DoD）

1. **功能归属**：`TianyiService` 不再定义 §2 的 53 个方法（AST 断言），全部经 MRO 从 `InstallFlowMixin` / `InstallPostFlowMixin` 继承；
2. **体量**：`py_modules/install_flow.py` 与 `py_modules/install_post_flow.py` 均 **< 1500 行**（预估 ≈1,100 / ≈1,160）；`tianyi_service.py` 行数相对执行前减少 **≥ 2,000 行**（预估 −2,150±5%）；
3. **契约零 diff**：`git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json` 为空；`from tianyi_service import` 的既有名字（§4.1）全部可导入；
4. **边界**：两个新文件 `grep` 无 `import tianyi_service` / `from tianyi_service` / `TianyiService.` / `isinstance(self, TianyiService)`（0 命中）；
5. **依赖方向**：新文件只 import stdlib + 既有叶子模块 + `service_common`；两文件之间**无 import**（互调一律 `self.`）；
6. **状态零改动**：`__init__` 与任何状态属性零 diff；无新增惰性属性；
7. **测试**：定向 257 例与全量 `pytest -q` 的**失败集合**与执行前逐条一致（Windows 环境失败）或全绿（Linux）；新增 `tests/test_install_flow_mixin.py` 全绿；`tests/test_service_contract.py` 追加后全绿；
8. **静态**：`python -m compileall` 通过；`ruff check`（新模块按严规则 `E9,F63,F7,F82` 起）0 error；mypy 白名单（若已含新模块）0 error；
9. **文档**：同步 `docs/ARCHITECTURE.md` + `.en.md`（目录图/分层图、`tianyi_service.py:行号` 引用改方法名锚点）、`docs/DEVELOPMENT.md` + `.en.md`（测试清单）、`CHANGELOG.md`、`ROADMAP.md` 状态；版本按仓库惯例 patch release（如 v0.38.x/v0.39.0，与并行任务协调版本号，**不要重复占号**）；
10. **打包冒烟**（可选，Linux）：`bash scripts/package.sh --out-dir /tmp/freedeckcy-package` 产出的 zip 含 `py_modules/install_flow.py` / `install_post_flow.py`（`PACKAGE_DIRS` 自动复制，无需改构建脚本）；
11. **手工冒烟**（Linux/SteamOS 或 mock）：一次完整安装（单包 + 分卷）→ Steam 注册；一次卸载（含 compatdata 清理）；一次失败收尾重试；一次批量安装（≤20）。

---

## 10. 风险与回滚

| 风险 | 等级 | 触发场景 | 对策 |
| --- | --- | --- | --- |
| **patch 目标漏迁/错迁**（最大风险） | 高 | §6.1 的 32 行未全部迁移，或把 §6.2 的"不要迁"误迁 | 迁移后立即跑定向 257 例；`tests/sim/support.py` 的 fetch_* 采用**双打桩**（install_flow + svc_module，覆盖搬走/未搬两条路径）；迁移清单写进 commit message，review 对照 |
| `service_common` 前置未完成 | 高 | 直接开始 2A-1，新模块 `ImportError` | 第 0 步先跑 §3.3 校验命令；缺的 helper 先落 commit 1；**禁止**复制实现或反向 import |
| 并行工作树行号漂移 / 同文件写冲突 | 高 | 其它 agent 正在改 `tianyi_service.py` / `service_common.py` / `test_service_contract.py` | 执行前 `git status` + §1.3 重取；只动白名单文件；`test_service_contract.py` 冲突时改用独立契约测试文件 |
| 常量 `from X import CONST` 值拷贝导致 patch 失效 | 中 | 测试若 patch 常量（实测**没有**任何测试 patch 本域常量，只读取） | 常量定义在"实际使用它的模块"（§3.4）；主文件 re-export 同一对象（`is` 断言） |
| 搬走后主类保留方法解析不到 helper | 中 | commit 1 删了 helper 定义但没加 import | §4.1(b) 一次性加齐；commit 1 后跑定向测试验证 |
| 异常类两份实现导致 `except` 失效 | 中 | `ArchiveRepairScheduled` / `InstallRetryable` 在主文件与新文件各定义一份 | **只在 `service_common` 定义一次**，两模块 import 同一对象（§3.3） |
| 拆分 PR 顺手改逻辑 | 高（人为） | 看到 bug 想修 | 明文规则：只允许"移动 + import + 引用改名 + `_task_to_view` 注解"；行为修复单独 PR；`git diff -M --color-moved` 抽查删除≈新增（2,089 行物理块 vs 2,038 行方法体 + 头/导入） |
| 新文件超 1500 行 | 低 | 估算偏差 | 现有预估 ≈1,100 / ≈1,160，余量 >300；超限时把 `_safe_extract_tar`/`_merge_*`（21~26）切到独立 `install_extract_flow.py`（备选方案，需同步 REFACTOR_PLAN） |
| 桌面环境测试失败误判为回归 | 中 | Windows 已知 24 例失败 | §8.3 基线表 + clean HEAD 复现；只比较失败集合差异 |
| 安装链路冒烟需要真实 Linux/Steam | 中 | 本机 Windows 无法手工全流程 | 至少跑完整定向测试 + sim 套件（`tests/sim/` 5 文件覆盖安装/重启/aria2 故障/sevenzip）；真实冒烟在 CI/Linux 或 mock 环境补 |

**回滚总则**：4 个逻辑 commit 均为纯搬迁，无数据迁移、无状态格式变化 → `git revert <commit>` 即回上一版；回滚后清 `__pycache__`、重启插件即可，`state.json` 无需迁移。发现行为差异优先 revert 再定位，不在拆分 commit 上叠加修复。

---

## 附录 A：与 REFACTOR_PLAN §6.1 差异速查（执行时引用）

- **方法数**：§6.1 目标 53 = 27 + 26 ✅（同 §2）；§2.0 的"62"含 9 个 tasks/面板相邻方法（§2.3），**不搬**。
- **patch 迁移**：§6.1 估算 15–20 行；**实测 32 行 / 7 文件**（§6.1 表）；§6.1 点名的 `_launch_external`、`probe_resume_support` **不要迁**（§6.2）。
- **前置**：§6.1 假设 1A 已就位；**实际未就位** → 增加 commit 1（§3.3 的 16 个符号）。
- **行数**：方法体 995 + 1,043 = 2,038 行；物理块 2,089 行；预估新文件 1,080–1,120 / 1,140–1,180（均 <1500）。
- **类限定引用**：0（与 §6.1 一致）；4 个 `@staticmethod` 原样搬。
- **基类顺序**：追加到末尾（与 §3.7 建议顺序不同、与本仓库实际落法一致，§4.5）。
- **后续衔接**：本 PR 后 `tasks_flow`（阶段 4A）拆走 `_readd_task_download` 等时，`_schedule_archive_repair` 的 `self._readd_task_download()` 自动解析；`uninstall` 的 `self._install_lock_for()` 已在新 mixin；**无需回头改本域**。

## 附录 B：拆分前后必跑检索命令

```powershell
cd F:/app/freedeck/freedeckCY
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'

# 1) 结构 + 体量（AST；期望：banned hits 无、still in main: []、两新文件 <1500、主文件下降）
@'
import ast, os
NEW = {"py_modules/install_flow.py": "InstallFlowMixin",
       "py_modules/install_post_flow.py": "InstallPostFlowMixin"}
BANNED = ("import tianyi_service", "from tianyi_service", "TianyiService.", "isinstance(self, TianyiService)")

def methods(path, cls_name):
    tree = ast.parse(open(path, encoding="utf-8").read())
    cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name][0]
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

main_own = methods("py_modules/tianyi_service.py", "TianyiService")
for path, cls_name in NEW.items():
    if not os.path.exists(path):
        print(path, "-> 尚未创建（拆分前）"); continue
    src = open(path, encoding="utf-8").read()
    hits = [pat for pat in BANNED if pat in src]
    print(path, "| mixin methods:", len(methods(path, cls_name)), "| banned hits:", hits or "无")
    print("   still in main:", sorted(main_own & methods(path, cls_name)))
for path in ["py_modules/tianyi_service.py"] + list(NEW):
    if os.path.exists(path):
        n = len(open(path, encoding="utf-8").read().splitlines())
        print("%-34s %5d lines  (<1500: %s)" % (path, n, "OK" if n < 1500 else "FAIL"))
print("main class method count:", len(main_own))
'@ | & $py -

# 2) 契约面零 diff
git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json

# 3) 测试模块级 patch 目标清单（与 §6.1「必迁」/ §6.2「保留」逐行对照）
@'
import ast, glob

BASES = {"svc_module", "svc", "tianyi_service"}

def dotted(node):
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr); node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id); return ".".join(reversed(parts))
    return ""

for path in sorted(glob.glob("tests/**/*.py", recursive=True)):
    src = open(path, encoding="utf-8-sig").read()
    try:
        tree = ast.parse(src)
    except SyntaxError:
        continue
    for n in ast.walk(tree):
        if not (isinstance(n, ast.Call) and (dotted(n.func) or "").endswith("setattr")):
            continue
        args = n.args
        target = None
        if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str) \
                and args[0].value.startswith("tianyi_service."):
            target = args[0].value
        elif len(args) >= 2 and dotted(args[0]) in BASES \
                and isinstance(args[1], ast.Constant) and isinstance(args[1].value, str):
            target = dotted(args[0]) + "." + args[1].value
        if target:
            print("%s:%d  %s" % (path, n.lineno, target))
'@ | & $py -

# 4) 移动完整性（人工抽查：删除 2,089 行 ≈ 新增 2,038 行方法体 + 头/import；排除头/import 差异）
git diff -M --stat
git diff --color-moved=dimmed-zebra
```

> 上述命令均为只读检查。第 1 条拆分前应打印"尚未创建"、拆分后应打印 `banned hits: 无` + 两行 `still in main: []` + 两新文件 `<1500 OK` + 主文件行数下降约 2,150；第 2 条输出必须为空；第 3 条用于与 §6.1/§6.2 逐行对照（拆分后"必迁"行应全部指向 `install_flow` / `install_post_flow`）；第 4 条人工抽查删除/新增是否一致。

## 附录 C：并发协作注意事项（工作树有多种拆分任务并行时）

1. **执行前**：`git status --short` + `git log --oneline -3` 记录起点；若 `py_modules/tianyi_service.py` / `py_modules/service_common.py` 有其它 agent 的在途未提交改动，**暂停**，等其落定或明确分工后开工（REFACTOR_PLAN §12"并行任务冲突"）。
2. **行号**：每次开工先跑 §1.3 重取；不要跨天复用本文件 S1 行号。
3. **共享文件**：`service_common.py` 可能与 1A 补全任务重叠——只补缺、不重构；`tests/test_service_contract.py` 可能与契约任务重叠——只追加、不重写。
4. **文档/版本**：多域并行时各自只在 `CHANGELOG.md` 追加自己的小节；版本号由 release 负责统一（不要各自 bump 到同一版本）。
5. **本文件只读**：执行代码的 agent **不要修改** `docs/INSTALL_FLOW_PLAN.md` 的行为性约定；实测行号/偏差可另起 `docs/INSTALL_FLOW_PLAN_EXECUTION_NOTES.md`（新文件）记录，避免污染计划锚点。
