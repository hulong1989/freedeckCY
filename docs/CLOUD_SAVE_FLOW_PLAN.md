# freedeckCY 云存档域拆分计划（CLOUD_SAVE_FLOW_PLAN，阶段 2B 执行规格）

> 状态：**已完成（v0.42.0）**：`cloud_save_flow.py`（722 行 / 16 方法）、`cloud_save_restore_flow.py`（996 行 / 13 方法）、`cloud_path_flow.py`（1,195 行 / 26 方法）已落地，主文件 11,103 → 8,347 行，全量 2,886 tests。以下保留原始执行计划作为历史参考。
> 目标：把云存档域 **55 个方法（方法代码 2,726 行；含方法间空行 2,781 行）** 从 [`py_modules/tianyi_service.py`](../py_modules/tianyi_service.py) 拆到
> `cloud_save_flow.py` / `cloud_save_restore_flow.py` / `cloud_path_flow.py` 三个 mixin，**零行为变更**，
> `main.py` / `tianyi_http.py` / `py_modules/__init__.py` / `plugin.json` 零 diff。
> 写作基线：**v0.38.0（`git HEAD = 9bd61a4`）**，`py_modules/tianyi_service.py` = **14,340 行 / 369 个类方法**。
> 行号约定：文中行号均指 **v0.38.0 基线**。与 REFACTOR_PLAN §6.2 的行号相差恒为 **−58**
> （1B 删 MOD 常量块 + 1A 已迁出的 `_safe_int`/`_launch_external` 等前置行）。**行号会随并行拆分漂移，方法名才是稳定锚点**；
> 开工前用 [附录 A](#附录-a行号与方法一键重算) 重算一遍即可，不要手工改行号。

---

## 0. TL;DR

| 目标文件 | mixin | 方法数 | 方法代码行 | 物理区间（v0.38.0） | 估算文件行数 |
| --- | --- | --- | --- | --- | --- |
| `py_modules/cloud_path_flow.py` | `CloudPathFlowMixin` | **26** | 1,112 | 4513–5650 | ≈ **1,200** |
| `py_modules/cloud_save_restore_flow.py` | `CloudSaveRestoreFlowMixin` | **13** | 948 | 3496–3631、3689–3915、3917–4511 | ≈ **1,010** |
| `py_modules/cloud_save_flow.py` | `CloudSaveFlowMixin` | **16** | 666 | 3381–3494、3633–3687、5652–6161 | ≈ **735** |
| `py_modules/tianyi_service.py` | — | **−55** | 方法代码 **−2,726**；删除区间 3381–6162 = **−2,782** 行（含方法间空行） | — | 14,340 → ≈ **11,520** |

结论（按重要性排序）：

1. **物理块连续、无夹花**：v0.38.0 的 3381–6161 行 **全部**是云存档域方法，中间没有别的域；
   与 REFACTOR_PLAN §2.3「55 方法 / 2,782 行」吻合（本文 55 方法 = 16+13+26，方法代码 2,726 行；§6.2 的 20/17/18 per-file 方法数只是估算，见 [附录 C](#附录-c与-refactor_plan-62-的差异)）。
2. **跨文件互调只有 6 条**（[§4.3](#43-三文件互调矩阵)），全部走 `self.` MRO 解析，三个新模块之间**不互相 import 类**（唯一例外：`cloud_save_flow` 从 `cloud_path_flow` 取 `CLOUD_SAVE_DATE_FORMAT` 常量）。
3. **测试 patch 面 = 5 处模块级 setattr（4 个名字，分布在 2 个测试文件）+ 1 处 import 契约**（[§5.2](#52-模块级-patch-目标迁移必须)）；其余 cloud 测试全是实例级 patch / `config` 模块对象 patch，零迁移。
4. **两个硬前置**：① 阶段 1A 的 `service_common.py` 已提供 `_is_within_dir` / `_now_wall_ts` / `_safe_int`
   （v0.38.0 只有后两者中的 `_safe_int`；缺 `_now_wall_ts`/`_is_within_dir` 时**不能**反向 `from tianyi_service import`，必须先补 1A）；
   ② 按 §6 顺序先落 2A 安装域，再落 2B（不是代码依赖，而是主文件行数预算与评审顺序）。

**不在本次范围**：任何行为修复（恢复 plan/apply 的既有风险由 ROADMAP §3 的独立补测试任务处理）、`state.json`/manifest 格式、
savevault/localimport/tasks/installed 等阶段 4 方法、`main.py`/`tianyi_http.py` 改动。

---

## 1. 基线事实（v0.38.0 实测，AST 统计）

**两个快照**（并行拆分会持续改动工作区，全文只允许用一个口径）：

| 快照 | 来源 | 主文件 | 类声明 | 云存档块偏移 |
| --- | --- | --- | --- | --- |
| **S0（本文主锚点）** | `git show HEAD:py_modules/tianyi_service.py`（commit `9bd61a4` / v0.38.0，干净可复现） | **14,340 行 / 369 方法** | `TianyiService` @ **:514**（4 个基类） | — |
| S1（写作时工作区，仅方向参考） | 2026-12-07 13:1x 实测（1A 部分完成 + 1D community 落在工作区，仍在变动） | 13,866 行 / 349 方法 | @ :482（5 个基类，含 `CommunityFlowMixin`） | **−32**（1D 社区块在云存档块之后，不影响该偏移；1A 继续搬 helper/常量后会再变） |

> 实测：云存档 **55 个方法在 S0/S1 的方法体逐字节完全一致**（纯位置漂移）→ 本文的方法归属、依赖、patch 面分析对两个快照都成立，**只有行号需按 [附录 A](#附录-a行号与方法一键重算) 重取**。执行第 0 步必须重取，不要手工平移。

| 指标 | 数值 | 锚点 |
| --- | --- | --- |
| `tianyi_service.py` | 14,340 行 / 369 个类方法 | `class TianyiService` :514 |
| 当前基类 | `UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin` | :514 |
| 云存档域连续块 | **3381–6161（2,781 行，含方法间空行后 2,782）** | `get_settings` 结束于 3379，其后即云存档；6163 起是 tasks/uninstall 域 |
| 云存档常量块 | 237–273（10 个 `CLOUD_SAVE_*`，37 行） | 见 [§3.1](#31-cloud_save_-常量归属) |
| 模块级 helper（1A 后迁 `service_common`） | `_now_wall_ts` :281、`_is_within_dir` :353、`_safe_int`（已在 `service_common`，:53 import） | 前置条件见 [§0](#0-tldr) |
| 三个新文件预估 | 1,200 / 1,010 / 735 行，均 < 1500 | 预算 ratchet 见 [§7](#7-验收) |

与 REFACTOR_PLAN §6.2 行号的换算：**v0.38.0 行号 = §6.2 行号 − 58**。例如 §6.2「上传状态机 3439–3553」= 本文 3381–3495；
「5710–6220」= 本文 5652–6162。这个偏移是 1B/1A 已落地改动，不是笔误。

---

## 2. 三个文件的精确规格

文件头 docstring 用 [REFACTOR_PLAN §3.1](REFACTOR_PLAN.md) 模板（从 `tianyi_service.TianyiService` 拆出的第 N 块 + 职责 + 只依赖 `self.*`/叶子模块/service_common/同域常量）。
**新文件不新增/不删除 `__init__` 任何状态**（状态全部留在主类，§3.3）。

### 2.1 `cloud_save_flow.py` / `CloudSaveFlowMixin`（16 方法 / 666 行）

| 方法 | 行 | 行数 | 职责 / 备注 |
| --- | --- | --- | --- |
| `_new_cloud_save_state` | 3381–3399 | 19 | 上传状态初值（`last_result` 取自 store） |
| `_copy_cloud_save_result` | 3401–3417 | 17 | 结果行深拷贝（固定字段集合） |
| `_cloud_save_state_snapshot_locked` | 3419–3431 | 13 | 锁内快照（results 逐条 copy） |
| `_set_cloud_save_state` | 3433–3474 | 42 | 状态 patch：stage 白名单 / 数值钳制 / 结果拷贝 |
| `_get_cloud_save_state_snapshot` | 3476–3479 | 4 | 加锁读快照 |
| `_cancel_cloud_save_task` | 3481–3494 | 14 | 取消后台上传任务（`shutdown`/`clear_login` 入边） |
| `get_cloud_save_upload_status` | 3633–3635 | 3 | **RPC**：上传状态 |
| `start_cloud_save_upload` | 3637–3687 | 51 | **RPC**：登录校验 + 建任务（`_run_cloud_save_upload_task`） |
| `_maybe_schedule_launcher_repair` | 5652–5669 | 18 | 3DS 旧快捷方式修复的调度（`maintenance_tick`/`launch_installed_game` 入边；功能上属模拟器/安装域，但 §6.2 按物理块划入本域） |
| `_repair_emulator_launchers` | 5671–5705 | 35 | 上述修复的实际执行（`ensure_emulator`/`create_launch_wrapper`/`_profile_install_overrides`） |
| `_poll_game_watch` | 5707–5719 | 13 | gamewatch 轮询，`end` 事件 → 自动上传（`maintenance_tick` 入边） |
| `_maybe_auto_cloud_upload` | 5721–5754 | 34 | 退出后自动上传：设置/登录/任务/30s 防抖 → `start_cloud_save_upload(game_ids=[…])` |
| `_cloud_save_fingerprint` | 5756–5785 | 30 | sha256(相对路径/大小/mtime_ns)，≤5000 文件 |
| `_archive_single_game_saves` | 5787–5881 | 95 | 7z 打包 + 写 `manifest.json` v2（含 playtime） |
| `_cleanup_cloud_save_temp_paths` | 5883–5895 | 13 | 临时文件/目录清理（**被 restore/path 跨文件调用 5 次**，见 §4.3） |
| `_run_cloud_save_upload_task` | 5897–6161 | 265 | 上传任务主体：scanning→packaging→uploading→completed/failed，指纹跳过、结果落 store |

常量（本模块定义）：`CLOUD_SAVE_TASK_STAGES`（原 237–244）、`CLOUD_SAVE_UPLOAD_ROOT`（原 255）。

导入（精确）：

```python
from __future__ import annotations
import asyncio, hashlib, json, os, shutil, tempfile, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import config
from emulator_manager import create_launch_wrapper, ensure_emulator
from seven_zip_manager import SevenZipError
from tianyi_client import TianyiApiError, upload_archive_to_cloud
from service_common import _now_wall_ts, _safe_int
from cloud_path_flow import CLOUD_SAVE_DATE_FORMAT   # 同域单向依赖，见 §3.1
```

### 2.2 `cloud_save_restore_flow.py` / `CloudSaveRestoreFlowMixin`（13 方法 / 948 行）

| 方法 | 行 | 行数 | 职责 / 备注 |
| --- | --- | --- | --- |
| `_new_cloud_save_restore_state` | 3496–3519 | 24 | 恢复状态初值 |
| `_copy_cloud_save_restore_result` | 3521–3531 | 11 | 结果行拷贝 |
| `_cloud_save_restore_state_snapshot_locked` | 3533–3562 | 30 | 锁内快照 |
| `_set_cloud_save_restore_state` | 3564–3619 | 56 | 状态 patch（stage 白名单等） |
| `_get_cloud_save_restore_state_snapshot` | 3621–3624 | 4 | 加锁读快照 |
| `_clear_cloud_save_restore_plan` | 3626–3631 | 6 | 清 plan + 清理临时目录（跨文件调 cleanup） |
| `get_cloud_save_restore_status` | 3689–3691 | 3 | **RPC**：恢复状态（物理上落在 §6.2「RPC 3691–3750」区间，按功能归本文件） |
| `list_cloud_save_restore_options` | 3693–3805 | 113 | **RPC**：列云端版本（login → `list_cloud_archives` → 按游戏分组 → 时间解析/格式化） |
| `mark_cloud_save_restore_failed` | 3807–3818 | 12 | **RPC**：外部失败标记（HTTP/main 层 catch 调用） |
| `list_cloud_save_restore_entries` | 3820–3915 | 96 | **RPC**：下载指定版本 → entries + 冲突统计 |
| `_plan_emulator_save_restore` | 3917–4021 | 105 | 模拟器存档恢复计划（`build_restore_targets` + `_build_restore_copy_plan`） |
| `plan_cloud_save_restore` | 4023–4284 | 262 | **RPC**：生成 plan（冲突探测、不写文件、requires_confirmation） |
| `apply_cloud_save_restore` | 4286–4511 | 226 | **RPC**：执行恢复（覆盖前备份 `backups/cloud-save-*`、失败计数、playtime 合并、prune） |

常量（本模块定义）：`CLOUD_SAVE_RESTORE_TASK_STAGES`（原 245–253）。

导入（精确）：

```python
from __future__ import annotations
import asyncio, hashlib, os, shutil, time, uuid
from typing import Any, Dict, List, Sequence
import config
from emulator_saves import build_restore_targets
from tianyi_client import TianyiApiError, list_cloud_archives
from service_common import _now_wall_ts, _safe_int
```

### 2.3 `cloud_path_flow.py` / `CloudPathFlowMixin`（26 方法 / 1,112 行）

按四组职责排列（与 REFACTOR_PLAN §6.2「4571–5709」= 本文 4513–5651 完全一致）：

**A. 路径规范化 / Proton 前缀 / 版本时间 / 恢复选项（4513–4696）**

| 方法 | 行 | 行数 | 职责 |
| --- | --- | --- | --- |
| `_normalize_existing_dir` | 4513–4518 | 6 | 规范化 + 目录存在校验（空路径不落 cwd） |
| `_normalize_dir_path` | 4520–4529 | 10 | `realpath(expanduser)`，允许目录暂不存在 |
| `_dedupe_paths` | 4531–4558 | 28 | 去重 + 父目录覆盖压缩 + `MAX_SOURCE_PATHS` 截断 |
| `_extract_proton_relative_path` | 4560–4596 | 37 | 从 source/archive_rel 提取 Proton 用户目录相对路径 |
| `_resolve_current_compat_user_dir` | 4598–4607 | 10 | 经 `resolve_tianyi_shortcut_sync` 解析 compat 用户目录 |
| `_build_cloud_save_game_key` | 4609–4619 | 11 | 稳定 game-key（re 清洗；兜底 `game_<ts>`） |
| `_parse_cloud_save_version_timestamp` | 4621–4635 | 15 | 版本名 → 秒级时间戳（`CLOUD_SAVE_DATE_FORMAT`） |
| `_format_cloud_save_version_time` | 4637–4645 | 9 | 时间戳 → 可读时间（回退原名） |
| `_collect_cloud_restore_games` | 4647–4696 | 50 | 恢复选项按游戏分组 |

**B. 备份迁移 / manifest 解析 / 匹配（4698–4984）**

| 方法 | 行 | 行数 | 职责 |
| --- | --- | --- | --- |
| `_migrate_legacy_backup_roots` | 4698–4724 | 27 | 旧 `.freedeckcy-bak-*` → `backups/legacy/`（sha1 去重命名） |
| `_migrate_all_legacy_backups` | 4726–4740 | 15 | 遍历 installed_games 的 `restore_roots`；**`maintenance_tick` 入边** |
| `_prune_cloud_save_backups` | 4743–4760 | 18 | **`@staticmethod`**：保留最近 10 份 `backups/cloud-save-*` |
| `_normalize_cloud_restore_entries` | 4762–4878 | 117 | manifest entries 规范化（`_is_within_dir` 防 `../` 逃逸） |
| `_extract_manifest_playtime_payload` | 4880–4907 | 28 | manifest playtime 提取/校验 |
| `_merge_cloud_restore_playtime` | 4909–4984 | 76 | 恢复后时长合并（取较大值；调 installed/panel） |

**C. 候选发现（Proton / Ludusavi / 模拟器，4986–5332）**

| 方法 | 行 | 行数 | 职责 |
| --- | --- | --- | --- |
| `_build_cloud_save_match_tokens` | 4986–5007 | 22 | 标题/安装路径匹配 token |
| `_dedupe_existing_paths` | 5009–5011 | 3 | `_dedupe_paths(require_existing=True)` 包装（savevault 复用） |
| `_should_keep_cloud_save_dir` | 5013–5062 | 50 | 扫描目录白/黑名单判定 |
| `_scan_cloud_save_paths` | 5064–5093 | 30 | 深度优先扫描（`SCAN_MAX_DEPTH`/`SCAN_MAX_MATCHES`） |
| `_collect_cloud_save_paths_from_proton` | 5095–5120 | 26 | Proton 前缀模板扫描（`PROTON_BASE_DIRS`） |
| `_collect_cloud_save_paths_from_install` | 5122–5147 | 26 | 安装目录白名单兜底（`INSTALL_FALLBACK_DIRS`） |
| `_collect_cloud_save_candidates` | 5149–5332 | **184** | 候选构建：installed → 模拟器分支 / Ludusavi + Proton 合并 + playtime 快照（调 `_snapshot_record_playtime`） |

**D. 下载解压 / 恢复目标 / copy plan（5334–5650）**

| 方法 | 行 | 行数 | 职责 |
| --- | --- | --- | --- |
| `_download_and_extract_cloud_restore_version` | 5334–5407 | 74 | 列版本 → 下载 → 7z 解压 → manifest/entries（失败清理 temp） |
| `_resolve_cloud_restore_target_candidates` | 5409–5520 | 112 | 恢复目标推断（同机/跨机、模拟器、`TianyiInstalledGame`） |
| `_build_restore_copy_plan` | 5522–5620 | 99 | copy_pairs/plan_items + 冲突采样（`_is_within_dir` 边界） |
| `_compute_common_working_dir` | 5622–5650 | 29 | 7z 打包工作目录（单目录保留目录名） |

常量（本模块定义）：`CLOUD_SAVE_DATE_FORMAT`（原 254）、`CLOUD_SAVE_PROTON_BASE_DIRS`（256–262）、
`CLOUD_SAVE_INSTALL_FALLBACK_DIRS`（263–269）、`CLOUD_SAVE_SCAN_MAX_DEPTH`（270）、`CLOUD_SAVE_SCAN_MAX_MATCHES`（271）、
`CLOUD_SAVE_MAX_SOURCE_PATHS`（272）、`CLOUD_SAVE_RESTORE_CONFLICT_SAMPLES`（273）。

导入（精确）：

```python
from __future__ import annotations
import asyncio, hashlib, json, os, re, shutil, tempfile, time
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple
import config
from emulator_saves import collect_emulator_save_paths, restore_roots
from save_manifest import load_manifest, match_manifest, resolve_manifest_paths
from steam_shortcuts import resolve_tianyi_shortcut_sync
from tianyi_client import TianyiApiError, download_cloud_archive, list_cloud_archives
from tianyi_store import TianyiInstalledGame
from service_common import _is_within_dir, _now_wall_ts, _safe_int
```

> 体量余量：`cloud_path_flow.py` ≈1,200 行是三个文件里最接近上限的（仍 <1500）。若实测超限，
> 按 §9.2 的模式再切：把 **B 组 manifest 解析 + copy plan**（`_normalize_cloud_restore_entries`、`_extract_manifest_playtime_payload`、
> `_merge_cloud_restore_playtime`、`_build_restore_copy_plan`，合计 320 行）并入 restore flow → path ≈880 / restore ≈1,330，两个文件仍 <1500。

---

## 3. 常量与导入迁移

### 3.1 `CLOUD_SAVE_*` 常量归属

> 规则（REFACTOR_PLAN §3.2/§12）：常量定义在**实际使用它的模块**；跨模块 `from X import CONST` 只在"同域单向、且无测试 patch 该常量"时允许。
> 实测：**没有任何测试 patch `CLOUD_SAVE_*`**（唯一接触点是 import，见 §5.3），因此常量可按使用点分配。

| 常量 | 原行 | 使用方（新模块） | 归属 |
| --- | --- | --- | --- |
| `CLOUD_SAVE_TASK_STAGES` | 237–244 | `_set_cloud_save_state` | `cloud_save_flow.py` |
| `CLOUD_SAVE_RESTORE_TASK_STAGES` | 245–253 | `_set_cloud_save_restore_state` | `cloud_save_restore_flow.py` |
| `CLOUD_SAVE_DATE_FORMAT` | 254 | `_parse_cloud_save_version_timestamp`（path）+ `_run_cloud_save_upload_task`（save flow） | **`cloud_path_flow.py`**（save flow 单向 import；见下） |
| `CLOUD_SAVE_UPLOAD_ROOT` | 255 | `_run_cloud_save_upload_task` | `cloud_save_flow.py` |
| `CLOUD_SAVE_PROTON_BASE_DIRS` | 256–262 | `_collect_cloud_save_paths_from_proton` | `cloud_path_flow.py` |
| `CLOUD_SAVE_INSTALL_FALLBACK_DIRS` | 263–269 | `_collect_cloud_save_paths_from_install`（path）+ 主文件 `_discover_save_source_paths`（savevault，阶段 4） | `cloud_path_flow.py` + 主文件 re-export |
| `CLOUD_SAVE_SCAN_MAX_DEPTH` | 270 | `_scan_cloud_save_paths`（path）+ 主文件 `_flatten_save_source_paths`（savevault，阶段 4） | `cloud_path_flow.py` + 主文件 re-export |
| `CLOUD_SAVE_SCAN_MAX_MATCHES` | 271 | `_scan_cloud_save_paths` | `cloud_path_flow.py` |
| `CLOUD_SAVE_MAX_SOURCE_PATHS` | 272 | `_dedupe_paths` | `cloud_path_flow.py` |
| `CLOUD_SAVE_RESTORE_CONFLICT_SAMPLES` | 273 | `_build_restore_copy_plan` | `cloud_path_flow.py` |

**必须保留的 re-export（主文件）**：

- `CLOUD_SAVE_DATE_FORMAT`：`tests/test_cloud_save_version.py:14` 直接 `from tianyi_service import CLOUD_SAVE_DATE_FORMAT`（§1.3 模块级 import 契约，测试零改动）；
- `CLOUD_SAVE_SCAN_MAX_DEPTH`、`CLOUD_SAVE_INSTALL_FALLBACK_DIRS`：主文件 12814–13480 的 savevault 方法
  （`_flatten_save_source_paths` :13288–13355、`_discover_save_source_paths` :13399–13480）**仍解析主模块全局名**，
  在阶段 4E/4F 搬走之前必须能 import 到 → 主文件写：
  `from cloud_path_flow import CLOUD_SAVE_DATE_FORMAT, CLOUD_SAVE_INSTALL_FALLBACK_DIRS, CLOUD_SAVE_SCAN_MAX_DEPTH, CloudPathFlowMixin  # noqa: F401`
  （阶段 4E/4F 落地后再删这两个常量 re-export）。

### 3.2 主文件 import 增删（v0.38.0 行号）

| 行 | 现状 | 改动 | 说明 |
| --- | --- | --- | --- |
| :53 | `from service_common import _launch_external, _safe_int` | 扩为 `_is_within_dir, _launch_external, _now_wall_ts, _safe_int` | **前置 1A** 必须已把这两个 helper 迁入 `service_common`，不得反向 import |
| :89 | `from emulator_saves import build_restore_targets, collect_emulator_save_paths, restore_roots` | 改为只 import `collect_emulator_save_paths` | `build_restore_targets`/`restore_roots` 成为三新模块专用；`collect_emulator_save_paths` 仍被主文件 savevault `_discover_save_source_paths` 使用 |
| :94 | `from save_manifest import load_manifest, match_manifest, resolve_manifest_paths` | **整行删除** | 三个名字只被 `_collect_cloud_save_candidates` 使用 |
| :130–141 | `from tianyi_client import (...)` | 删除其中 `download_cloud_archive`、`list_cloud_archives`、`upload_archive_to_cloud` 3 个名字行 | 其余（`fetch_access_token`/`fetch_download_url`/`get_user_account`/`probe_resume_support`/`resolve_share`/`TianyiApiError`/`build_tls_context`）其它域仍用 |
| 新增（:52 后） | — | `from cloud_path_flow import ...`（含 3 个 re-export 常量，见 §3.1）、`from cloud_save_restore_flow import CloudSaveRestoreFlowMixin`、`from cloud_save_flow import CloudSaveFlowMixin` | 3 行 |
| :514 | `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin):` | 末尾追加 `CloudSaveFlowMixin, CloudSaveRestoreFlowMixin, CloudPathFlowMixin` | 三个 mixin 之间无同名方法（55 个新方法 + 现 369 个均唯一，搬迁前用附录 A 的唯一性检查复核） |

可删除但**不要删**的 import：`gamewatch.GameWatcher`（:93，`__init__` 创建 `self._game_watcher`，状态留在主类）、
`seven_zip_manager.SevenZipManager`（实例 `self.seven_zip` 留在 `__init__`；云存档只 import `SevenZipError`）、
`backup_migrate`/`save_vault`（savevault 域，阶段 4）。

---

## 4. 跨域调用

### 4.1 出边：云存档 → 其它域（共 8 处，全部 `self.` 继承调用，拆分后行为不变）

| 被调方法 | 域 | 调用方（新文件） | 次数 |
| --- | --- | --- | --- |
| `check_login_state` | login | `start_cloud_save_upload`、`list_cloud_save_restore_options`、`list_cloud_save_restore_entries`、`plan_cloud_save_restore` | 4 |
| `_invalidate_panel_cache` | panel | `_merge_cloud_restore_playtime`、`_repair_emulator_launchers` | 2 |
| `_find_installed_record` | installed | `_merge_cloud_restore_playtime` | 1 |
| `_snapshot_record_playtime` | playtime | `_collect_cloud_save_candidates` | 1 |
| `_profile_install_overrides` | profiles | `_repair_emulator_launchers` | 1 |

### 4.2 入边：其它域 → 云存档（拆分后必须继续可解析；全部 `self.` 调用，MRO 天然成立）

| 调用方（主类，域） | v0.38.0 行 | 调用 |
| --- | --- | --- |
| `__init__`（core） | 517–652 | 只初始化/持有状态（:545 `_legacy_backup_migration_done`、:547–548 `_launcher_repair_*`、:605–609 上传状态、:610–626 `_cloud_save_state`、:627–650 恢复状态/plan、:607 `_game_watcher`） |
| `initialize`（core） | 669–694 | :685–686 注入 `last_result`；不调方法 |
| `shutdown`（core） | 696–742 | :730 `_cancel_cloud_save_task`、:731 `_clear_cloud_save_restore_plan` |
| `maintenance_tick`（core） | 744–814 | :801 `_maybe_schedule_launcher_repair`、:802 `_migrate_all_legacy_backups`、:800 `_poll_game_watch` |
| `clear_login`（login） | 1422–1463 | :1447 `_cancel_cloud_save_task`、:1448 `_set_cloud_save_state` |
| `launch_installed_game`（installed） | 8026–8073 | :8059 `_maybe_schedule_launcher_repair` |
| `_installed_record_session_key`（playtime） | 1465–1475 | `_normalize_dir_path` |
| `scan_installed_games`（installed） | 9815–10081 | `_normalize_dir_path`、`_normalize_existing_dir` |
| `_discover_save_source_paths`（savevault，阶段 4） | 13399–13480 | `_collect_cloud_save_candidates`、`_build_cloud_save_match_tokens`、`_dedupe_existing_paths`、`_normalize_dir_path`、`_normalize_existing_dir` |
| `_normalize_save_vault_allowed_roots`（savevault） | 13715–13746 | `_normalize_dir_path` |
| `build_save_vault_restore_plan`（savevault） | 13748–13806 | `_normalize_dir_path` |

> 入边结论与 REFACTOR_PLAN §2.3 一致：core 5、savevault 10、login 2、installed 2、playtime 1。
> savevault 是**阶段 4**才搬，本阶段它留在主类里继续用 `self.` 调三新文件的 helper —— 这正是 "cloud path 必须先于 savevault 拆" 的原因。

### 4.3 三文件互调矩阵

共 6 条，全部 `self.` 继承调用：

| 方向 | 调用方 → 被调方 |
| --- | --- |
| path → save | `_download_and_extract_cloud_restore_version` → `_cleanup_cloud_save_temp_paths` |
| save → path | `_archive_single_game_saves` → `_compute_common_working_dir`；`_run_cloud_save_upload_task` → `_collect_cloud_save_candidates` |
| restore → path | `plan_cloud_save_restore` → 8 个（`_build_cloud_save_game_key`、`_build_restore_copy_plan`、`_download_and_extract_cloud_restore_version`、`_extract_manifest_playtime_payload`、`_extract_proton_relative_path`、`_normalize_dir_path`、`_resolve_cloud_restore_target_candidates`、`_resolve_current_compat_user_dir`）；`list_cloud_save_restore_options` → 3 个（`_collect_cloud_restore_games`、`_parse_cloud_save_version_timestamp`、`_format_cloud_save_version_time`）；`list_cloud_save_restore_entries` → 2 个（`_build_cloud_save_game_key`、`_download_and_extract_cloud_restore_version`）；`apply_cloud_save_restore` → 2 个（`_merge_cloud_restore_playtime`、`_prune_cloud_save_backups`）；`_plan_emulator_save_restore` → `_build_restore_copy_plan` |
| restore → save | `_cleanup_cloud_save_temp_paths`（4 处：`_clear_cloud_save_restore_plan`、`_plan_emulator_save_restore`、`list_cloud_save_restore_entries`、`plan_cloud_save_restore`） |

> `_cleanup_cloud_save_temp_paths` 按 §6.2 物理块留在 `cloud_save_flow.py`（13 行，7 个调用方中 5 个在别的文件）。
> 若评审更看重内聚，也可把它挪到 `cloud_path_flow.py`（行为完全等价，仅归属变化）；**两种取法都行，但 PR 里只能选一种并写进 commit message**。
> 若未来要给单个 mixin 写独立单测，这类跨文件 `self.` 调用需要组合实例；现有测试都用 `TianyiService`（含 `__new__`）→ 不受影响。

---

## 5. 测试与 patch 目标

### 5.1 定向测试（v0.38.0 实测 120 例，与 REFACTOR_PLAN §10.2 数字一致）

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -m pytest `
  tests/test_cloud_auto.py tests/test_cloud_save_version.py tests/test_emulator_saves.py `
  tests/sim/test_cloud_save_sim.py tests/sim/test_restore_sim.py `
  tests/test_feature_integration.py tests/test_backend_fixes.py -q
```

| 文件 | 例数 | 与本域关系 / 迁移注意事项 |
| --- | --- | --- |
| `tests/test_cloud_auto.py` | 9 | gamewatch 状态机、Ludusavi 匹配、自动上传、指纹、store 持久化；**纯实例级** |
| `tests/test_cloud_save_version.py` | 22 | 版本时间解析/格式化 → **`cloud_path_flow`**；`:14` import 契约（见 §5.2） |
| `tests/test_emulator_saves.py` | 34 | 大部分直接测 `emulator_saves.py` 叶子模块；云存档相关：候选（`_collect_cloud_save_candidates`）、恢复目标、legacy 备份迁移、prune、空路径归一；**唯一模块级 patch 在 :109–114** |
| `tests/sim/test_cloud_save_sim.py` | 9 | 全链路仿真（FakeCloud）；`patch_cloud()` 是**唯一需要迁移的 3 个模块级 patch 源头** |
| `tests/sim/test_restore_sim.py` | 2 | 只 patch `config.DECKY_SEND_DIR`（模块对象共享，**零迁移**） |
| `tests/test_feature_integration.py` | 21 | RPC/契约为主；云存档相关只有实例 patch `service._collect_cloud_save_candidates`（:459–521），**零迁移** |
| `tests/test_backend_fixes.py` | 23 | 云存档相关仅 `service._poll_game_watch = lambda`（:616，实例级）；其余属安装/日志等其它域 |

### 5.2 模块级 patch 目标迁移（必须）

**① `tests/sim/support.py:281–283`（`patch_cloud`）** —— 3 个名字按"方法体解析所在模块"拆成 4 个目标：

```python
# tests/sim/support.py 顶部新增（:20 附近，与 import tianyi_service as svc_module 并列）
import cloud_path_flow, cloud_save_flow, cloud_save_restore_flow

def patch_cloud(monkeypatch, cloud: FakeCloud) -> FakeCloud:
    monkeypatch.setattr(cloud_save_flow, "upload_archive_to_cloud", cloud.upload)          # 原 :281
    monkeypatch.setattr(cloud_path_flow, "list_cloud_archives", cloud.list)               # 原 :282
    monkeypatch.setattr(cloud_save_restore_flow, "list_cloud_archives", cloud.list)       # 新增：restore flow 也引用该名字
    monkeypatch.setattr(cloud_path_flow, "download_cloud_archive", cloud.download)        # 原 :283
```

> **关键坑**：`list_cloud_archives` 被 **两个**新模块引用（path 的 `_download_and_extract_cloud_restore_version`、restore 的
> `list_cloud_save_restore_options`），而 `from tianyi_client import list_cloud_archives` 是**逐模块值绑定**。
> 只 patch 一个模块 → 另一半测试会真的去连天翼云盘（离线 CI 直接失败/挂起）。必须两处都 patch。
> 若想少一行，可把 `list_cloud_save_restore_options` 改成 `self._list_cloud_archives(...)` 包装 —— **但那是行为/结构改动，违反"纯搬迁"，不要在本 PR 做**。
> `svc_module` 的其余 patch（`add_or_update_tianyi_shortcut`、`fetch_access_token`、`fetch_download_url`，:169–171）属安装/登录域，**保持不动**。

**② `tests/test_emulator_saves.py:109–114`** —— 字符串目标改名 + 顶部加 import：

```python
import cloud_path_flow
...
    monkeypatch.setattr(
        "cloud_path_flow.collect_emulator_save_paths",     # 原 "tianyi_service.collect_emulator_save_paths"
        lambda record: emulator_saves.EmulatorSaveResult([str(save)], "gba", "mGBA", True, [str(save)]),
    )
```

（该用例调 `service._collect_cloud_save_candidates()`，方法体在 `cloud_path_flow`，全局名解析到新模块。）

**③ 无需迁移、但必须保持成立的契约**：

| 位置 | 内容 | 处理 |
| --- | --- | --- |
| `tests/test_cloud_save_version.py:14` | `from tianyi_service import CLOUD_SAVE_DATE_FORMAT, TianyiService` | **测试零改动**，靠主文件 re-export（§3.1） |
| `tests/sim/test_restore_sim.py:15,54` | `monkeypatch.setattr(config, "DECKY_SEND_DIR", ...)` | `config` 是同一模块对象，零迁移 |
| `tests/sim/support.py:291` | `monkeypatch.setattr(service, "check_login_state", ...)`（实例） | 零迁移 |
| `tests/test_feature_integration.py:462,521` | `monkeypatch.setattr(service, "_collect_cloud_save_candidates", ...)`（实例） | 零迁移 |
| `tests/test_backend_fixes.py:616` | `service._poll_game_watch = lambda`（实例） | 零迁移 |

> 已用 `Select-String` 全量扫过 `tests/`：除上述 ①②③ 外，**没有**其它 cloud 专属模块级 patch 目标
> （`load_manifest`/`match_manifest`/`resolve_manifest_paths`/`build_restore_targets`/`restore_roots`/`download/upload/list_cloud_*`
> 均无测试 patch；`test_cloud_auto.py` 是**直接调用** `save_manifest.*`，不是 patch）。
> 写作时工作区还可见并行新增的 `tests/test_cloud_save_plan_apply.py`（52 例，plan/apply + 纯 helper）：它只 patch `config`/`save_manifest`
> **模块对象**与实例属性，**零迁移**；合入后应纳入 2B 定向门禁。

### 5.3 新增契约测试 `tests/test_cloud_save_flow_mixin.py`（≈90 行，模板 = `tests/test_mods_flow_mixin.py`）

1. `issubclass(TianyiService, CloudSaveFlowMixin/CloudSaveRestoreFlowMixin/CloudPathFlowMixin)` 且 MRO 顺序稳定；
2. 关键方法 `hasattr`：8 个 RPC（`start_cloud_save_upload`、`get_cloud_save_upload_status`、`list_cloud_save_restore_options`、
   `list_cloud_save_restore_entries`、`mark_cloud_save_restore_failed`、`plan_cloud_save_restore`、`apply_cloud_save_restore`、
   `get_cloud_save_restore_status`）+ `_run_cloud_save_upload_task`、`_collect_cloud_save_candidates`、
   `_build_restore_copy_plan`、`_poll_game_watch`、`_maybe_auto_cloud_upload`、`_cloud_save_fingerprint`、`_normalize_dir_path`；
3. 常量在"实际使用模块"：`cloud_path_flow.CLOUD_SAVE_DATE_FORMAT/PROTON_BASE_DIRS/INSTALL_FALLBACK_DIRS/SCAN_MAX_*/…`、
   `cloud_save_flow.CLOUD_SAVE_TASK_STAGES/CLOUD_SAVE_UPLOAD_ROOT`、`cloud_save_restore_flow.CLOUD_SAVE_RESTORE_TASK_STAGES`；
   且 `tianyi_service.CLOUD_SAVE_DATE_FORMAT` 仍可导入；
4. 无反向 import（`py_modules/cloud_*_flow.py` 不含 `tianyi_service`）；
5. 每个文件 ≤1500 行；
6. 纯搬迁断言：AST 统计三 mixin 方法数 = **55**，且与主文件方法集合**不相交**（主文件不再定义这 55 个名字）。
   `_prune_cloud_save_backups` 是 staticmethod：测试里 `TianyiService._prune_cloud_save_backups(keep=2)`（`test_emulator_saves.py:404`）经 MRO 仍成立，契约测试可加一条防回归。

若届时 `tests/test_service_contract.py`（阶段 0 护栏）已合入，**同一 PR** 把三个 cloud 模块加进它的 `FLOW_MODULES` / `CORE_MIXINS` 表（该文件设计为对并发拆分宽容，未落地模块会 skip，不会阻塞）。

### 5.4 Windows 本机实测与门禁口径

本机（Windows）为**开发环境**，生产目标是 Linux/SteamOS。本机单独运行实测：

| 文件 | 结果 | 说明 |
| --- | --- | --- |
| `test_cloud_auto.py` | **9 passed** | — |
| `test_cloud_save_version.py` | **22 passed** | — |
| `test_emulator_saves.py` | 17 passed / **17 failed** | 失败全部依赖 `monkeypatch.setenv("HOME")` + Linux 存档目录；Windows `os.path.expanduser` 不看 `HOME` → 环境限制，非回归 |
| `tests/sim/test_cloud_save_sim.py` | 4 passed / **5 failed** | 同 HOME 根因（模拟器候选为空 → 上传计数 (1,0,2)≠(3,0,0)） |
| `tests/sim/test_restore_sim.py` | **2 passed** | — |
| `test_feature_integration.py` | **21 passed** | 单独运行全绿；与 backend_fixes 同进程混跑时曾出现 2 例 profiles 用例失败，属顺序/环境敏感，以 Linux CI 为准 |
| `test_backend_fixes.py` | 19 passed / **4 failed** | symlink 拒绝、0600 权限、日志宽度/损坏 state 等 Windows 语义用例（非云存档、非本拆分引入） |

→ **门禁必须跑在 Linux/SteamOS 上，期望 120/120 全绿**；Windows 上判断拆分回归时以 "改动前后失败集合完全一致" 为准（先记基线，再对比）。
已知 Windows 噪声：0600/0700 权限、symlink、/proc、HOME 语义（与 `docs/DEVELOPMENT.md` 记录一致）。

---

## 6. 实施顺序（单 PR、3 个逻辑 commit，每个 commit 自带可绿测试）

> 顺序理由：path 是另外两个文件共同依赖的 helper 层，先落它后，restore/save flow 里对 path helper 的调用从"主类方法"变成 mixin 方法（`self.` 不变）；
> 且 path 先落能让 `_collect_cloud_save_candidates`（save flow 的入口依赖）先到位。

| commit | 内容 | 同步改动（必须同 commit，否则 patch 失效） |
| --- | --- | --- |
| **C1** `refactor(cloud): extract path flow` | 新建 `cloud_path_flow.py`（26 方法 + 7 常量）；主类删 4513–5650、删常量 254/256–273；基类追加 `CloudPathFlowMixin`；删除主文件 `save_manifest` import 行、`emulator_saves` 两个名字、`tianyi_client` 三个名字；主文件 import `CloudPathFlowMixin` + 3 个 re-export 常量 | `tests/sim/support.py`：`list_cloud_archives`(→path)、`download_cloud_archive`(→path)；`tests/test_emulator_saves.py:110` → `cloud_path_flow.collect_emulator_save_paths` |
| **C2** `refactor(cloud): extract restore flow` | 新建 `cloud_save_restore_flow.py`（13 方法 + `RESTORE_TASK_STAGES`）；主类删 3496–3631、3689–3915、3917–4511，删常量 245–253；基类追加 `CloudSaveRestoreFlowMixin` | `tests/sim/support.py` 再补 `list_cloud_archives` → `cloud_save_restore_flow`（第二个绑定） |
| **C3** `refactor(cloud): extract save flow` | 新建 `cloud_save_flow.py`（16 方法 + `TASK_STAGES`/`UPLOAD_ROOT`）；主类删 3381–3494、3633–3687、5652–6162，删常量 237–244、255；基类追加 `CloudSaveFlowMixin`；新增 `tests/test_cloud_save_flow_mixin.py`；同步 `tests/test_service_contract.py`（若已合入） | `tests/sim/support.py`：`upload_archive_to_cloud` → `cloud_save_flow` |

> 表中行号均为 **v0.38.0 基线锚点**；后一个 commit 会因前一个 commit 的删除而漂移，实际删除**按方法名/常量名**执行，行号只用于定位。

每个 commit 后跑：`pytest -q`（全量）+ [§5.1](#51-定向测试v0380-实测-120-例与-refactor_plan-102-数字一致) 定向集 + 附录 B 的静态检索。
也可以拆成 3 个独立 PR（顺序 path → restore → save），但 2B 整体仍只对应 REFACTOR_PLAN 的一个逻辑步骤。

**基线行数换算（不要直接套 §6.3 的 ≤8,000）**：v0.38.0 上单独落 2B，主文件 ≈ **11,520 行**。
公式：`新行数 = 起点行数 − 2,782（连续块+空行）− 37（常量）− 4（可删 import 行）+ 3（mixin import 行）`。
§6.3 的 ≤8,000 是 "1A–1D + 2A + 2B 全部落地" 后的合并值；本阶段 ratchet 应按上式在 PR 里手工下调，并对三新文件断言 ≤1500。

---

## 7. 验收

- [ ] `git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json` **为空**；
- [ ] 主文件行数 = 起点 − 2,820（±5%；见 §6 公式），三个新文件均 **<1500 行**（预估 1,200 / 1,010 / 735）；
- [ ] 定向 120 例在 **Linux/SteamOS** 全绿（Windows 见 §5.4 口径）；全量 pytest 用例数不少于 v0.38.0 基线（`docs/DEVELOPMENT.md` 记录 2744+，以本机 `--collect-only` 实测为准）；
- [ ] 新增 `tests/test_cloud_save_flow_mixin.py` 全绿（55 方法 / 常量归属 / 无反向 import / 行数 ratchet）；
- [ ] `ruff check`、`mypy`（新模块白名单）、`python -m compileall` 通过；
- [ ] 手工冒烟（Linux/SteamOS 或 mock）：一次云存档上传（含 emulator 候选）→ 退出 gamewatch 自动上传；一次 `list_*` 三连 + `plan_cloud_save_restore`（**只 plan，不 apply**）；重启插件后 `get_*_status` 恢复 `last_result`；
- [ ] `state.json` / manifest 格式零变化；云存档恢复 plan/apply 的既有行为零变化；
- [ ] 文档同步：[`docs/ARCHITECTURE.md`](ARCHITECTURE.md) / [`.en.md`](ARCHITECTURE.en.md)（架构图 "约 14.1k 行"、5.11 自动云存档、链路 B 云存档、关键函数索引——其中约 10 处 `tianyi_service.py:行号` 链接陈旧，**顺手改成方法名锚点**，不要继续维护行号）、
      [`docs/DEVELOPMENT.md`](DEVELOPMENT.md) / [`.en.md`](DEVELOPMENT.en.md)（测试清单/调试章节引用）、`CHANGELOG.md`、[`docs/ROADMAP.md`](ROADMAP.md) 现状数字；
- [ ] 三个新模块头注释写明"从 `tianyi_service.TianyiService` 拆出（阶段 2B，v0.38.0 行号锚点）"。

---

## 8. 风险与回滚

| # | 风险 | 等级 | 触发场景 / 对策 |
| --- | --- | --- | --- |
| R1 | **模块级 patch 目标失效** | **高** | `tests/sim/support.py:281–283` 3 名字 → 4 目标；`tests/test_emulator_saves.py:110`。漏改的典型症状：sim 测试去连真实天翼云盘（离线挂起/`NodeNotFound`）。按 §5.2 清单逐行改 + 先跑定向再跑全量 |
| R2 | **`list_cloud_archives` 双模块绑定** | **中高** | path + restore 两个模块各自 `from tianyi_client import list_cloud_archives`；`setattr` 只改一个模块不影响另一模块的全局名。必须两处都 patch（§5.2 ①）；这是本域**最容易漏**的一行 |
| R3 | **`CLOUD_SAVE_*` re-export 丢失** | 中 | 主文件 savevault（阶段 4 前未搬）仍引用 `CLOUD_SAVE_SCAN_MAX_DEPTH`/`CLOUD_SAVE_INSTALL_FALLBACK_DIRS`；`test_cloud_save_version.py:14` 依赖 `CLOUD_SAVE_DATE_FORMAT`。删这几个 re-export 会 `NameError`/`ImportError` —— 阶段 4E/4F 完成前**不允许删**（§3.1） |
| R4 | **1A 前置未就绪** | 高（易发现） | 新模块需要 `service_common._is_within_dir/_now_wall_ts`；v0.38.0 只有 `_safe_int`。未就绪时**禁止** `from tianyi_service import ...`（循环导入），先补 1A。开工命令：`Select-String -Path py_modules/service_common.py -Pattern 'def _is_within_dir|def _now_wall_ts'` |
| R5 | 跨文件 `self.` 调用（6 条） | 低 | 三个 mixin 都继承进同一 `TianyiService`，MRO 解析与现单类一致；不要为"更内聚"而改写逻辑。`_cleanup_cloud_save_temp_paths` 归属二选一，写进 commit message（§4.3） |
| R6 | launcher repair 两个方法功能上属模拟器/安装域 | 低 | 按 §6.2 物理块划入 `cloud_save_flow`（`_maybe_schedule_launcher_repair` 在 §2.3 关键方法清单里）。若 2A 评审坚持归安装域，需在 2A PR 拿走并从本节删除——**同一 PR 内不允许两边都定义** |
| R7 | `_migrate_legacy_backup_roots`/`_migrate_all_legacy_backups` 名义像 savevault | 低 | 物理上在 path 块内（4698–4740），被 `maintenance_tick` 调用，且 `_prune_cloud_save_backups` 被 `apply_cloud_save_restore` 调用 → 归 `cloud_path_flow`。阶段 4E 拆 savevault 时它们**已不在主类**，savevault 通过 `self.` 复用即可 |
| R8 | Windows 本机测试环境噪声 | 中 | 17+5 例 HOME 语义失败 + backend_fixes 4 例权限/符号链接失败；先记录基线失败集合，再断言"diff 为空"。门禁以 Linux 为准（§5.4） |
| R9 | 拆分 PR 顺手修 bug（恢复 plan/apply 会真实覆盖文件） | **高（人为）** | 明文规则：只允许"移动 + import + 引用改名"；ROADMAP §3 的补充测试/修复单独 PR。review 用 `git diff --color-moved=dimmed-zebra` 抽查删除行≈新增行 |
| R10 | 并行拆分导致行号漂移 | 低 | 本文所有区间可用附录 A 脚本重算；方法名集合（55 个）是稳定契约，契约测试用方法名而非行号 |
| R11 | `cloud_path_flow.py` 逼近 1500 行 | 低 | 预估 1,200；超限时按 §2.3 备注把 B 组 manifest/copy-plan（320 行）并入 restore flow |
| R12 | 与 release/packaging/其它域并行改动冲突 | 中 | 开工前 `git pull --rebase`；只改本 PR 声明的 6 个文件（3 新模块 + 主文件 + 2 测试文件 + 文档）；`main.py`/`tianyi_http.py` 不碰 |

**回滚**：单 PR 3 个纯移动 commit，`git revert`（或按 commit 逆序 revert）即回滚；无数据迁移、无 `state.json`/manifest 变更。
回滚后清 `__pycache__`、重装插件包即可。若只 C1 有问题，可单独 revert C1 并保留 C2/C3（三文件之间只有 `self.` 调用与 1 个常量 import，只要对应方法仍在主类即可解析）。

---

## 附录 A：行号与方法一键重算

> 行号锚定 v0.38.0；任何并行拆分落地后先跑此脚本，把 3 个 flow 的方法数/区间刷新，再按新行号改文档表格（方法名不变）。

```powershell
# workdir = 仓库根。HEAD 版本（写作基线）；若要对照当前工作区，去掉 `["git","show","HEAD:..."]` 改成 open(path)
& 'C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe' -c @"
import ast, subprocess
src = subprocess.check_output(['git','show','HEAD:py_modules/tianyi_service.py']).decode('utf-8-sig')
tree = ast.parse(src)
cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'TianyiService')
funcs = {f.name: f for f in cls.body if isinstance(f, (ast.FunctionDef, ast.AsyncFunctionDef))}
print('lines', len(src.splitlines()), 'methods', len(funcs), 'class', cls.lineno)
for n, f in funcs.items():
    if n.startswith(('_cloud', 'cloud')) or n in ('plan_cloud_save_restore','apply_cloud_save_restore',
        'list_cloud_save_restore_options','list_cloud_save_restore_entries','mark_cloud_save_restore_failed',
        'get_cloud_save_upload_status','get_cloud_save_restore_status','start_cloud_save_upload',
        'get_settings','_normalize_dir_path','_build_restore_copy_plan','_poll_game_watch'):
        print(n, f.lineno, f.end_lineno)
"@
```

方法归属清单（用于校验拆分是否漏方法，55 个名字）：
`_new_cloud_save_state` `_copy_cloud_save_result` `_cloud_save_state_snapshot_locked` `_set_cloud_save_state` `_get_cloud_save_state_snapshot`
`_cancel_cloud_save_task` `get_cloud_save_upload_status` `start_cloud_save_upload` `_maybe_schedule_launcher_repair`
`_repair_emulator_launchers` `_poll_game_watch` `_maybe_auto_cloud_upload` `_cloud_save_fingerprint` `_archive_single_game_saves`
`_cleanup_cloud_save_temp_paths` `_run_cloud_save_upload_task`｜`_new_cloud_save_restore_state` `_copy_cloud_save_restore_result`
`_cloud_save_restore_state_snapshot_locked` `_set_cloud_save_restore_state` `_get_cloud_save_restore_state_snapshot`
`_clear_cloud_save_restore_plan` `get_cloud_save_restore_status` `list_cloud_save_restore_options` `mark_cloud_save_restore_failed`
`list_cloud_save_restore_entries` `_plan_emulator_save_restore` `plan_cloud_save_restore` `apply_cloud_save_restore`｜
`_normalize_existing_dir` `_normalize_dir_path` `_dedupe_paths` `_extract_proton_relative_path` `_resolve_current_compat_user_dir`
`_build_cloud_save_game_key` `_parse_cloud_save_version_timestamp` `_format_cloud_save_version_time` `_collect_cloud_restore_games`
`_migrate_legacy_backup_roots` `_migrate_all_legacy_backups` `_prune_cloud_save_backups` `_normalize_cloud_restore_entries`
`_extract_manifest_playtime_payload` `_merge_cloud_restore_playtime` `_build_cloud_save_match_tokens` `_dedupe_existing_paths`
`_should_keep_cloud_save_dir` `_scan_cloud_save_paths` `_collect_cloud_save_paths_from_proton` `_collect_cloud_save_paths_from_install`
`_collect_cloud_save_candidates` `_download_and_extract_cloud_restore_version` `_resolve_cloud_restore_target_candidates`
`_build_restore_copy_plan` `_compute_common_working_dir`

---

## 附录 B：拆分前后必跑命令（本 PR 专用）

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'

# 1) 定向（120 例）+ 新契约
& $py -m pytest tests/test_cloud_auto.py tests/test_cloud_save_version.py tests/test_emulator_saves.py `
  tests/sim/test_cloud_save_sim.py tests/sim/test_restore_sim.py tests/test_feature_integration.py `
  tests/test_backend_fixes.py tests/test_cloud_save_flow_mixin.py -q
# 2) cloud 专属模块级 patch 点（应只剩 support.py 4 行 + emulator_saves.py 1 行）
Select-String -Path tests/*.py,tests/sim/*.py -Pattern 'setattr\((cloud_|svc_module, "(upload_archive_to_cloud|list_cloud_archives|download_cloud_archive))'
# 3) 新文件禁止反向 import / 类限定引用（应 0 命中）
Select-String -Path py_modules/cloud_*_flow.py -Pattern 'import tianyi_service|from tianyi_service|TianyiService\.'
# 4) 契约面零 diff
git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py plugin.json
# 5) 行数：主文件 ≤ 起点−2,820±5%；三新文件 <1500
(Get-Content py_modules/tianyi_service.py).Count
Get-ChildItem py_modules/cloud_*_flow.py | ForEach-Object { "{0} {1}" -f $_.Name, (Get-Content $_.FullName).Count }
# 6) 移动完整性（人工抽查删除≈新增）
git diff -M --stat; git diff --color-moved=dimmed-zebra -- py_modules/
```

---

## 附录 C：与 REFACTOR_PLAN §6.2 的差异

| 项 | REFACTOR_PLAN §6.2 | 本文（v0.38.0 实测） | 结论 |
| --- | --- | --- | --- |
| 行号 | 3439–6220（17,130 行基线） | 3381–6161 | 统一 **−58** 偏移（1A/1B 已落地改动），不是笔误 |
| per-file 方法数 | 20 / 17 / 18 | **16 / 13 / 26** | 合计 55 与 §2.3 一致；§6.2 的 per-file 数是估算。**以本文方法表为准** |
| per-file 行数 | ≈690 / 960 / 1,140 | 666 / 948 / 1,112（+ 头/导入后的文件 ≈735 / 1,010 / 1,200） | 量级一致 |
| `get_cloud_save_restore_status` | 落在 §6.2「RPC 状态/启动 3691–3750」物理区间 | 归属 `cloud_save_restore_flow.py`（功能性是恢复 RPC） | 建议按本文归属；§6.2 的物理区间本来跨两个文件 |
| 主文件预算 | §6.3 ≤8,000（2A+2B 合计） | 2B 单独 = 起点−2,820 | 不要在本 PR 直接用 8,000 当 ratchet；按 §6 公式手工下调 |
| 测试 patch 面 | 「模块级 patch 仅 1 行」 | **实际 4 个名字 / 5 处 setattr** | §6.2 低估：`tests/sim/support.py:281–283` 的 3 个 tianyi_client patch 也是模块级（漏了会连真实云盘），必须按 §5.2 迁移 |
| 文档 | §3.8 通用要求 | ARCHITECTURE/DEVELOPMENT 的云存档行号链接约 10 处陈旧 | 本次顺手改成方法名锚点（§7） |

---

*本文只新增，未修改任何代码；行号基线 `git HEAD = 9bd61a4`（v0.38.0）。*
