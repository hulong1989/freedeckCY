# `diagnostics_flow.py` 拆分执行计划（阶段 1C：Diagnostics + Storage）

> 状态：**已完成（v0.40.0）**：16 个方法迁到 `diagnostics_flow.py`（660 行），5 个 helper 下沉 `service_common.py`，主文件 13,866 → 13,226 行。以下保留原始执行计划作为历史参考。
> 上位方案：[REFACTOR_PLAN.md §5.3](REFACTOR_PLAN.md)（原文：16 方法 / 617 行）；通用规则见 [REFACTOR_PLAN.md §3](REFACTOR_PLAN.md)。
> 目标：把 [`py_modules/tianyi_service.py`](../py_modules/tianyi_service.py) 中诊断 / 存储清理+选项 / 下载队列只读统计 / 模拟器健康 / `_plugin_version` 共 **16 个方法、617 行物理块**搬到新模块 `py_modules/diagnostics_flow.py`（本计划要创建的文件）的 `DiagnosticsFlowMixin`，**不改变任何 RPC / HTTP / 测试契约**。

---

## 0. TL;DR

| 项目 | 结论 |
| --- | --- |
| 目标文件 | `py_modules/diagnostics_flow.py`，类 `DiagnosticsFlowMixin`（新文件） |
| 搬运量 | 16 方法 / 593 行方法体；含方法间空行与 2 个分节注释为 **617 行物理块** |
| 主文件变化 | v0.39.0 `13,866` 行 → **`13,226` 行**（删 617 行 + 加 1 行 import，净 **-616**） |
| 新文件体量 | 预估 **≈660 行**（617 - 4 个块尾空行 + 文件头/import/类声明），硬约束 `<1500` |
| 状态/`__init__` | **零改动**（只读 `self.store` / `self.plugin` / `self.catalog`，§3.3） |
| 跨域出边 | **1 个方法 2 次**：`_read_download_queue_snapshot` → localimport 域的 `_download_queue_state_path()` / `_feature_bool()`（`self.` 合法，阶段 4 前仍在主类） |
| 跨域入边 | `update_flow.py:146`、`mod_profile_flow.py:144` 调 `self._plugin_version()`；RPC/HTTP 12 个调用点（8 个 main.py + 4 个 tianyi_http.py，见 §2.5） |
| 测试改动 | **2 行 patch 目标迁移**（`tests/test_diagnostics.py:27-28`）+ 契约测试新增/扩展；其余测试 **0 diff** |
| 前置依赖 | 阶段 1A 的 `service_common.py` 必须先提供 5 个 helper（见 §3.3），**禁止** `from tianyi_service import ...` |
| 最大风险 | 并发拆分导致行号漂移 / 同一文件写冲突；`svc_module.emulator_health` patch 路径；漏迁 2 行 patch 目标 |

---

## 1. 基线快照与行号漂移

### 1.1 两个快照

| 快照 | 来源 | `tianyi_service.py` 行数 | 类声明 | 说明 |
| --- | --- | --- | --- | --- |
| **S0（本计划主锚点）** | `git show HEAD:py_modules/tianyi_service.py`（commit `9bd61a4`，v0.38.0） | **14,340** | `TianyiService` @ `:514`（4 个基类） | 干净、可复现，评审以它为准 |
| **S1（工作区实时）** | 2026-12-07 13:04 工作区实测 | **13,866** | @ `:482`（5 个基类，已加 `CommunityFlowMixin`） | 1A 部分完成 + 1D（community）已落在工作区，**仍在变动** |

> 为什么两者相差 474 行：阶段 1D 把 20 个社区方法搬到了 `community_flow.py`（实测块删除 -442 行）；此外 1A/1D 在文件头部的 import 收敛与模块级 helper（`_is_within_dir` 等）迁移使 A 块以上累计再 -32 行。**1A 还将继续搬 helper/常量，行号会继续漂移。**
> 实测：16 个目标方法在 S0 与 S1 中**逐字节完全一致**（AST 对比 16/16 相同），所以本计划的"方法归属/依赖/patch 面"分析对两个快照都成立，**只有行号需要按 §1.3 重取**。

### 1.2 行号漂移公式（截至 S1）

| 区块 | S0 行号 | S1 行号 | 偏移 |
| --- | --- | --- | --- |
| A 存储清理（3 方法） | 8324–8356 | 8292–8324 | **-32**（1A/1D 的模块级改动） |
| B 存储选项（1 方法） | 9752–9758 | 9278–9284 | **-474**（-32 加上社区块 -442） |
| C 诊断（6 方法） | 10094–10524 | 9620–10050 | **-474** |
| D 下载队列/模拟器健康（6 方法 + 2 个分节注释） | 13982–14127 | 13508–13653 | **-474** |

> 1A 完成后，S0→S1 的偏移还会再增加（5 个 helper 从模块级 `def` 变成顶部 `import` 行，预计再 -50 左右）。**执行前必须用 §1.3 重取；本文件所有 S1 行号只作方向参考。**

### 1.3 行号重取命令（执行第 0 步必跑）

PowerShell（repo 根目录；只读、不改文件）：

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
@'
import ast, sys
p = "py_modules/tianyi_service.py"
src = open(p, encoding="utf-8").read()
lines = src.splitlines()
tree = ast.parse(src)
cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TianyiService"][0]
methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
M = ["_plugin_version","get_diagnostics","_runtime_version_check","run_diagnostics",
     "export_diagnostics","export_diagnostics_to_downloads","_storage_cleanup_paths",
     "scan_storage_cleanup","clean_storage_cleanup","get_storage_options",
     "_empty_download_queue_stats","_read_download_queue_snapshot","get_download_queue_stats",
     "list_download_queue","get_emulator_health","get_emulator_repair_plan"]
print("file lines:", len(lines), "| class:", cls.lineno, "-", cls.end_lineno)
for name in M:
    n = methods[name]
    print(f"{name}\t{n.lineno}-{n.end_lineno}\t{n.end_lineno - n.lineno + 1}")
'@ | & $py -
```

> 输出与 §2 表格逐行核对；若某方法行号与 S1 不同，**以本命令输出为准**，并按"方法名 → 行号"重建第 4 步的删除区间。

### 1.4 与 REFACTOR_PLAN 原文的偏差

- §2.8 / §5.3 的行号（如 `_plugin_version :10152`）是**拆分前 17,130 行基线**的行号；v0.38.0 把模块级 `MOD_*` 常量等迁走后，类体统一 **-58 行**。请用本文件的 S0 行号，不要用 §2.8 的数字。
- §5.3 的"主文件 ≈13,320 行"是旧估算（基于 1B 后 ≈13,940 的预估）。**实测 HEAD = 14,340**，本 PR 后目标 = **13,724 行**；阶段 1 总 gate（≤13,000）由 1A~1D 全部合入后达成，不作为 1C 单项验收线。
- §5.3 未覆盖的两点本计划已补：`svc_module.emulator_health` 的测试 patch 路径（§5.2 第 1 条）；`_plugin_version` 除 `update_flow.py` 外还被 `mod_profile_flow.py:144` 反向调用（§2.5）。

---

## 2. 16 方法精确清单（S0 行号 = HEAD `9bd61a4`）

> 列说明："跨域 self 调用" = 调用了**不随本域搬迁**的方法（阶段 4 前仍在主类，合法 `self.` 解析）；"同域 self 调用"指本域 16 个方法之间的调用。
> 所有方法**无装饰器**（无 `@staticmethod` / `@classmethod`），签名原样搬；本域**不使用任何模块级常量或类级常量**，唯一常量读取是 `config` 模块属性（`config.LOG_FILE` / `config.DEFAULT_LOG_FILE` / `config.DECKY_SEND_DIR` / `config.logger`）。
> typing 注解名（`Any` / `Dict` / `List` / `Mapping` / `Sequence` / `Tuple`）按各方法签名需要统一在 import 区提供，下面不逐方法重复。

### 2.1 诊断 6 方法（物理块 C）

#### 1) `_plugin_version` — S0 `10094-10109`（16 行）｜S1 `9620-9635`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`decky`、`json`、`os`
- 依赖 self 状态：无
- 反向入边：`update_flow.py:146`、`mod_profile_flow.py:144`（经 `_plugin_version_safe`）

#### 2) `get_diagnostics` — S0 `10111-10226`（116 行）｜S1 `9637-9752`
- 跨域 self 调用：无｜同域 self 调用：`self._plugin_version()`
- 模块级全局：`asyncio`、`asdict`、`config`、`decky`、`os`、`platform`、`re`、`time`、`_find_steam_root`、`_redact_text`、`_runtime_arch_name`、`_tail_text`、`_task_to_view`、`detect_proton_tool`、`is_droiddeck`、`emulator_status`、`supported_platforms`、`list_all_shortcuts_sync`
- 依赖 self 状态：`self.store`（`.tasks` / `.installed_games` / `.settings` / `.state_file`）、`self.catalog`（`.source` / `.json_path` / `.entries` / `.platform_counts()` / `.cover_index_total`）

#### 3) `_runtime_version_check` — S0 `10228-10250`（23 行）｜S1 `9754-9776`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`asyncio`、`os`；typing `Sequence`、`Tuple`
- 依赖 self 状态：无

#### 4) `run_diagnostics` — S0 `10252-10480`（229 行）｜S1 `9778-10006`
- 跨域 self 调用：无｜同域 self 调用：`self._plugin_version()`、`self._runtime_version_check()`
- 模块级全局：`aiohttp`、`asyncio`、`config`、`decky`、`os`、`re`、`shutil`、`time`、`build_tls_context`、`request_qr`、`_find_steam_root`、`_redact_text`、`_runtime_arch_name`、`_tail_text`、`detect_storage_options`、`list_all_shortcuts_sync`
- 依赖 self 状态：`self.store`、`self.catalog`

#### 5) `export_diagnostics` — S0 `10482-10503`（22 行）｜S1 `10008-10029`
- 跨域 self 调用：无｜同域 self 调用：`self.get_diagnostics()`、`self.run_diagnostics(include_network=True)`
- 模块级全局：`io`、`json`、`zipfile`
- 依赖 self 状态：无

#### 6) `export_diagnostics_to_downloads` — S0 `10505-10523`（19 行）｜S1 `10031-10049`
- 跨域 self 调用：无｜同域 self 调用：`self.export_diagnostics()`
- 模块级全局：`asyncio`、`os`、`time`、`_redact_text`、`_write_private_file`
- 依赖 self 状态：`self.store.settings.download_dir`、`self.plugin.downloads_dir`

### 2.2 存储清理 3 方法（物理块 A）

#### 7) `_storage_cleanup_paths` — S0 `8324-8334`（11 行）｜S1 `8292-8302`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`config`、`os`（`config.DECKY_SEND_DIR`）
- 依赖 self 状态：`self.store.settings`（`.download_dir` / `.install_dir`）、`self.plugin.downloads_dir`

#### 8) `scan_storage_cleanup` — S0 `8336-8339`（4 行）｜S1 `8304-8307`
- 跨域 self 调用：无｜同域 self 调用：`self._storage_cleanup_paths()`
- 模块级全局：`asyncio`、`_scan_storage_cleanup`（[`storage_cleanup.scan_storage_cleanup`](../py_modules/storage_cleanup.py) 别名）

#### 9) `clean_storage_cleanup` — S0 `8341-8355`（15 行）｜S1 `8309-8323`
- 跨域 self 调用：无｜同域 self 调用：`self._storage_cleanup_paths()`
- 模块级全局：`asyncio`、`config`（`config.logger`）、`_clean_storage_cleanup`（[`storage_cleanup.clean_storage_cleanup`](../py_modules/storage_cleanup.py) 别名）

### 2.3 存储选项 1 方法（物理块 B）

#### 10) `get_storage_options` — S0 `9752-9757`（6 行）｜S1 `9278-9283`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`asyncio`、`os`、`detect_storage_options`（[`storage_options.detect_storage_options`](../py_modules/storage_options.py)）
- 依赖 self 状态：`self.store.settings`（`.download_dir` / `.install_dir`）

### 2.4 下载队列统计 4 方法 + 模拟器健康 2 方法（物理块 D，含 2 个分节注释）

#### 11) `_empty_download_queue_stats` — S0 `13986-13999`（14 行）｜S1 `13512-13525`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`download_queue`（`ALL_STATUSES` / `DEFAULT_CONCURRENCY` / `DEFAULT_MAX_QUEUE_SIZE` / `DEFAULT_MAX_COMPLETE_HISTORY`）

#### 12) `_read_download_queue_snapshot` — S0 `14001-14041`（41 行）｜S1 `13527-13567`
- **跨域 self 调用：`self._download_queue_state_path()`（localimport 域）、`self._feature_bool(...)`（localimport 域，`@staticmethod`）**
- 同域 self 调用：`self._empty_download_queue_stats()`（**注意是纯内部调用，不要改成模块函数**）
- 模块级全局：`os`、`download_queue`（`DownloadQueue`）
- 说明：`_download_queue_state_path` S0 `12799-12801`、`_feature_bool` S0 `12737-12750` 属**阶段 4 localimport 域**，本阶段不搬；`self.` 跨 mixin 解析与现在同一个类一致（REFACTOR_PLAN §2.8 已确认）。

#### 13) `get_download_queue_stats` — S0 `14043-14051`（9 行）｜S1 `13569-13577`
- 跨域 self 调用：无｜同域 self 调用：`self._read_download_queue_snapshot()`
- 模块级全局：`asyncio`

#### 14) `list_download_queue` — S0 `14053-14059`（7 行）｜S1 `13579-13585`
- 跨域 self 调用：无｜同域 self 调用：`self.get_download_queue_stats()`
- 模块级全局：无

#### 15) `get_emulator_health` — S0 `14065-14092`（28 行）｜S1 `13591-13618`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`asyncio`、`config`（`config.logger.warning`）、`emulator_health`（`check_all`）；typing `Mapping`
- 依赖 self 状态：无

#### 16) `get_emulator_repair_plan` — S0 `14094-14126`（33 行）｜S1 `13620-13652`
- 跨域 self 调用：无｜同域 self 调用：无
- 模块级全局：`asyncio`、`config`（`config.logger.warning`）、`emulator_health`（`check_all` / `build_repair_plan` / `SUPPORTED_PLATFORMS`）；typing `Mapping`
- 依赖 self 状态：无（`platform` 是**形参**，不是 `platform` 模块，勿误删模块导入/误改）

### 2.5 入边（调用本域的外部位置，拆分后必须继续可用）

| 调用方 | 位置 | 目标方法 |
| --- | --- | --- |
| Decky RPC | [`main.py:474`](../main.py) | `scan_storage_cleanup` |
| Decky RPC | [`main.py:486`](../main.py) | `clean_storage_cleanup` |
| Decky RPC | [`main.py:758`](../main.py) | `get_storage_options` |
| Decky RPC | [`main.py:766`](../main.py) | `run_diagnostics` |
| Decky RPC | [`main.py:774`](../main.py) | `export_diagnostics_to_downloads` |
| Decky RPC | [`main.py:1536`](../main.py) | `get_download_queue_stats` |
| Decky RPC | [`main.py:1551`](../main.py) | `get_emulator_health` |
| Decky RPC | [`main.py:1563`](../main.py) | `get_emulator_repair_plan` |
| 本地 HTTP | [`tianyi_http.py:383`](../py_modules/tianyi_http.py) | `get_storage_options` |
| 本地 HTTP | [`tianyi_http.py:416`](../py_modules/tianyi_http.py) | `get_diagnostics` |
| 本地 HTTP | [`tianyi_http.py:424`](../py_modules/tianyi_http.py) | `run_diagnostics` |
| 本地 HTTP | [`tianyi_http.py:433`](../py_modules/tianyi_http.py) | `export_diagnostics` |
| 已拆分 mixin | [`update_flow.py:146`](../py_modules/update_flow.py) | `self._plugin_version()` |
| 已拆分 mixin | [`mod_profile_flow.py:144`](../py_modules/mod_profile_flow.py) | `self._plugin_version()` |

> `main.py` 的 RPC 包装名不变：`scan_tianyi_storage_cleanup`(:471)、`clean_tianyi_storage_cleanup`(:479)、`get_tianyi_storage_options`(:755)、`run_tianyi_diagnostics`(:763)、`export_tianyi_diagnostics_file`(:771)、`get_tianyi_download_queue`(:1523)、`get_tianyi_emulator_health`(:1544)、`get_tianyi_emulator_repair_plan`(:1556)；`list_download_queue` / `get_diagnostics` / `export_diagnostics` 不经 `main.py`（只经 HTTP 或内部调用）。
> **TianyiService 内部无其它方法调用这 16 个方法**（AST 实测：除本域方法之间的调用外，其余方法的 `self.<目标>()` 入边为 0），所以 1C 对主类其余逻辑零语义影响。

---

## 3. 新文件 `py_modules/diagnostics_flow.py`

### 3.1 文件头 docstring（与 `update_flow.py` / `mod*_flow.py` 风格一致）

```python
"""诊断 / 存储清理与选项 / 下载队列只读统计 / 模拟器健康。

从 tianyi_service.TianyiService 拆出的独立域（P0 渐进拆分，阶段 1C）：
- 诊断信息收集、自检、诊断包导出（diagnostics）
- 存储清理扫描/执行与存储位置选项（storage）
- 独立下载队列只读统计（download queue）
- 模拟器健康检查与修复计划（emulator health）
- 插件版本读取 _plugin_version（update 流程 / mod profile 反向依赖）

只依赖 self.store / self.plugin / self.catalog 与 service_common 的纯函数；
不反向导入 tianyi_service，也不 import 其它 *_flow 模块（跨域协作一律 self.xxx()）。
"""
```

### 3.2 导入清单（精确；缺一个都会在 `ruff F82` / 运行时暴露）

```python
from __future__ import annotations

import asyncio
import io
import json
import os
import platform
import re
import shutil
import time
import zipfile
from dataclasses import asdict
from typing import Any, Dict, List, Mapping, Sequence, Tuple

import aiohttp
import decky

import config
import download_queue
import emulator_health
from baidu_qr import request_qr
from emulator_manager import emulator_status, supported_platforms
from service_common import (
    _redact_text,
    _runtime_arch_name,
    _tail_text,
    _task_to_view,
    _write_private_file,
)
from steam_shortcuts import _find_steam_root, detect_proton_tool, is_droiddeck, list_all_shortcuts_sync
from storage_cleanup import clean_storage_cleanup as _clean_storage_cleanup
from storage_cleanup import scan_storage_cleanup as _scan_storage_cleanup
from storage_options import detect_storage_options
from tianyi_client import build_tls_context
```

导入来源对照（S0 行号）：

| 名字 | 现在在哪 | 新模块怎么拿 |
| --- | --- | --- |
| `_redact_text` / `_runtime_arch_name` / `_tail_text` / `_write_private_file` | `tianyi_service.py` 模块级 `def`：`497` / `462` / `472` / `487` | **阶段 1A 的 `service_common.py`**（`from service_common import ...`） |
| `_task_to_view` | `tianyi_service.py:423` 模块级 `def`（注解引用 `TianyiTaskRecord`） | 同上；1A 搬迁时需 `TYPE_CHECKING` 导注解类型（或改 `Any`） |
| `_find_steam_root` | `tianyi_service.py:118`（`from steam_shortcuts import ...`） | `from steam_shortcuts import _find_steam_root` |
| `detect_proton_tool` / `is_droiddeck` / `list_all_shortcuts_sync` | 同 `:118` 行 | `from steam_shortcuts import ...` |
| `emulator_status` / `supported_platforms` | `tianyi_service.py:78`（`from emulator_manager import ...`） | `from emulator_manager import ...` |
| `detect_storage_options` | `tianyi_service.py:92` | `from storage_options import detect_storage_options` |
| `_scan_storage_cleanup` / `_clean_storage_cleanup` | `tianyi_service.py:90-91` | `from storage_cleanup import ... as ...`（别名保持一致） |
| `request_qr` | `tianyi_service.py:63`（`from baidu_qr import ...`） | `from baidu_qr import request_qr` |
| `build_tls_context` | `tianyi_service.py:130`（`from tianyi_client import ...`） | `from tianyi_client import build_tls_context` |
| `download_queue` / `emulator_health` / `config` / `aiohttp` / `decky` | 模块对象导入（`tianyi_service.py:42/43/40/34/35`） | 原样 `import`（**模块对象必须是同一份**，否则 §5.1 的测试 patch 失效） |

### 3.3 硬前置：`service_common.py` 的 5 个 helper（阶段 1A）

- 执行 1C 前，`service_common.py` 必须已导出：`_redact_text`、`_runtime_arch_name`、`_tail_text`、`_task_to_view`、`_write_private_file`（REFACTOR_PLAN §5.1 的 20 个 helper 中的 5 个；常量 `_REDACT_PATTERN` 随 `_redact_text` 一起走）。
- 检查命令：

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
& $py -c "import sys; sys.path.insert(0, 'py_modules'); import service_common as s; print([n for n in ('_redact_text','_runtime_arch_name','_tail_text','_task_to_view','_write_private_file') if not callable(getattr(s,n,None))])"
```

> `pytest` 由 `tests/conftest.py` 自动把 `py_modules/` 加入 `sys.path`；但裸 `python -c` **不会**，所以本文所有 `python -c` 校验命令都带 `sys.path.insert(0, 'py_modules')`。

- 输出 `[]` 才能开始 1C；否则**先等 1A 合入**（或在 1C PR 前追加一个"1A-5-helper"前置 commit，且同步更新 `tianyi_service.py` 顶部改用 `from service_common import ...`，保持 `_redact_text` 等仍可从 `tianyi_service` 导入——`tianyi_http.py:15` 契约）。
- **禁止**在 `diagnostics_flow.py` 里 `from tianyi_service import ...`（循环导入）或复制 helper 实现（漂移）。
- 2026-12-07 13:04 工作区现状：`service_common.py` 只有 `_safe_int` / `_is_within_dir` / `_launch_external`，**上述 5 个尚未落地** → 当前 1C 处于阻塞态。

### 3.4 新文件结构与方法顺序（建议）

```
diagnostics_flow.py
├── 模块 docstring
├── import 区
└── class DiagnosticsFlowMixin:
    # 1) 诊断包（diagnostics）
    _plugin_version
    get_diagnostics
    _runtime_version_check
    run_diagnostics
    export_diagnostics
    export_diagnostics_to_downloads
    # 2) 存储清理（storage cleanup）
    _storage_cleanup_paths
    scan_storage_cleanup
    clean_storage_cleanup
    # 3) 存储选项（storage options）
    get_storage_options
    # 4) 下载队列（只读接入，不替换现有 aria2 / 任务流程）
    _empty_download_queue_stats
    _read_download_queue_snapshot
    get_download_queue_stats
    list_download_queue
    # 5) 模拟器健康（只探测，不下载、不写盘）
    get_emulator_health
    get_emulator_repair_plan
```

- 保持原方法体**逐字不动**（只改缩进上下文不需要改）；分节注释沿用主文件 `# --- ... ---` 风格。
- 类体只放这 16 个方法；`_plugin_version` 放第一位（它无依赖，且被 update/mods 反向调用）。
- 预估行数：搬入内容 613 行（617 - 4 个块尾空行）+ 文件头 ≈13 行 + import ≈28 行 + 类声明/分节注释 ≈10 行 ≈ **660 行**。

---

## 4. `tianyi_service.py` 改动（精确）

### 4.1 新增 import（+1 行）

S0 的导入区在 `:50-52` 已有 `from mod_install_flow import ...` / `from mod_profile_flow import ...` / `from mods_flow import ...`；S1 在 `:50` 已加 `from community_flow import ...`。
在 `mod_profile_flow` / `mods_flow` 之后追加：

```python
from diagnostics_flow import DiagnosticsFlowMixin
```

（不删除、不重排任何现有 import；见 §4.6。）

### 4.2 类基类追加

- S0：`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin):`
- 改为：`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, DiagnosticsFlowMixin):`
- 若 1D 已合入，同样**追加到末尾**：`..., CommunityFlowMixin, DiagnosticsFlowMixin)`（`UpdateFlowMixin` 保持在最前，与现状一致；追加末尾可最小化 diff，REFACTOR_PLAN §3.7）。
- **不改 `__init__`、不改任何状态属性**。

### 4.3 删除 4 段（共 617 行，按行号**从大到小**执行）

| 块 | 内容 | S0 删除区间 | S1 删除区间（13:04，仅参考） | 行数 | 删除后边界校验（前 → 后） |
| --- | --- | --- | --- | --- | --- |
| D | 下载队列 4 方法 + 模拟器健康 2 方法 + 其 2 个分节注释块 | `13982–14127` | `13508–13653` | **146** | `restore_backup` 末尾空行 → 保留 `# 6) 游玩统计` 注释块 → `_collect_playtime_session_events` |
| C | 诊断 6 方法（`_plugin_version` 起） | `10094–10524` | `9620–10050` | **431** | `open_installed_folder` :10092 → 空行 → `_install_lock_for` :10525 |
| B | `get_storage_options` + 尾随空行 | `9752–9758` | `9278–9284` | **7** | 前一方法（S0 `delete_game_comment` :9750 / S1 `report_shared_profile` :9276)→ `_find_scanned_executable` :9759 / :9285 |
| A | 存储清理 3 方法 + 尾随空行 | `8324–8356` | `8292–8324` | **33** | `_normalize_scan_title` :8321-8322 → `_library_prefs_path` :8357 |

- 每段含：方法体 + 方法间空行 + 块尾那 1 个空行；D 段额外含 `14061–14063`（`# 5) 模拟器健康`）分节注释与其后空行，以及块首 `13982–13984`（`# 4) 下载队列`）分节注释与其后空行。
- 删除后主文件应保持"方法间恰好 1 个空行"：A/B/C 删除后前后空行不会叠加（上表区间已包含尾随空行）；D 删除后 `restore_backup` 与 `# 6) 游玩统计` 之间保留 1 个空行。
- **接线顺序**：先按 §6 第 3 步把新 mixin 接入 `TianyiService`（此时主类仍保留全部 16 个方法副本，类内定义优先于 mixin，行为零变化），再按 **D → C → B → A 降序**搬迁并删除；每删一段后立即跑 §6 的"冒烟导入"命令与对应测试——删除后的方法由 mixin 提供，行为应与删除前一致。
- 删除边界自检（执行前跑、逐行比对）：

```powershell
Select-String -Path py_modules/tianyi_service.py -Pattern '^    (async )?def (restore_backup|_collect_playtime_session_events|open_installed_folder|_install_lock_for|_find_scanned_executable|_library_prefs_path|_normalize_scan_title)\b' |
  Select-Object LineNumber, Line
```

### 4.4 分节注释去留

- `# 4) 下载队列`、`# 5) 模拟器健康` 两个注释块**随 D 段搬走**（写进新文件对应分节）。
- `# 6) 游玩统计`（S0 `14128-14130` / S1 `13654-13656`）**保留**，属 playtime 域（阶段 4）。
- 若 A/B/C 段周围有域注释，保持原位；不要顺手改注释措辞。

### 4.5 明确不改的东西

- `__init__`（S0 `:517-652`）与任何实例状态、锁、`_feature_*` / localimport 域方法；
- `main.py` / `py_modules/tianyi_http.py` / `py_modules/__init__.py`（零 diff）；
- `state.json` / 下载队列文件 / 诊断包 zip 的文件名、内容字段、字段顺序、README 文案；
- 其它 `*_flow.py` 模块、`tests/` 中除 §5 明确列出的文件；
- 不修 bug、不改行为、不做格式化（纯搬迁）。

### 4.6 现有 import 的处理（保守方案：一律不动）

- `diagnostics_flow.py` 自己 import 全部依赖；`tianyi_service.py` 顶部**不删除**任何一行。理由：`ruff` 未启用 `F401`（`pyproject.toml` 只 select `E9,F63,F7,F82`），保留 import 无静态报错；且 `tests/test_feature_integration.py:687/689/721` 通过 `svc_module.emulator_health` 取模块对象再 patch——**删 `import emulator_health` 会 AttributeError**。
- 可在注释里标注"仅为 patch 路径/兼容保留"（可选）。
- 若后续单独做 import 清理（非本 PR），随之变成"仅被搬出方法使用"的名字有：`zipfile`(:28)、`download_queue`(:42)、`_scan_storage_cleanup`(:90)、`_clean_storage_cleanup`(:91)、`detect_storage_options`(:92)、`_find_steam_root`(:118 行内)、`supported_platforms`(:78 行内)、`_runtime_arch_name`/`_tail_text`/`_write_private_file`（1A 后为 import 行）。**`import emulator_health` 必须保留**。

---

## 5. 测试改动

### 5.1 必须迁移的模块级 patch 目标（唯一 2 行）

| 文件:行 | 现状 | 迁移为 | 原因 |
| --- | --- | --- | --- |
| [`tests/test_diagnostics.py:27`](../tests/test_diagnostics.py) | `monkeypatch.setattr("tianyi_service._find_steam_root", lambda: "")` | `monkeypatch.setattr("diagnostics_flow._find_steam_root", lambda: "")` | 方法体解析的是 `diagnostics_flow.__dict__` |
| [`tests/test_diagnostics.py:28`](../tests/test_diagnostics.py) | `monkeypatch.setattr("tianyi_service._tail_text", lambda path, limit=200: "")` | `monkeypatch.setattr("diagnostics_flow._tail_text", lambda path, limit=200: "")` | 同上；`_tail_text` 由 `service_common` 导入到新模块后仍是模块属性，可 patch |

> 迁移后 `run_diagnostics` / `get_diagnostics` 内的 `asyncio.to_thread(_tail_text, log_file, 300)` 会解析到 patch 后的函数（签名 `(path, limit)` 不变）。测试文件其余部分 A/B 块（`TianyiService.__new__` + `SimpleNamespace` 装 store/catalog/plugin）**一行不动**。

### 5.2 看起来相关、但**不要**迁移的 patch 点（逐条已核实，防误改）

| 位置 | 为什么不需要迁移 |
| --- | --- |
| [`tests/test_feature_integration.py:687/689/721`](../tests/test_feature_integration.py) `svc_module.emulator_health.check_all/build_repair_plan` | patch 的是 **`emulator_health` 模块对象**（同一份 Python 模块），只需 `tianyi_service` 保留 `import emulator_health`（§4.6） |
| [`tests/test_feature_integration.py:139-142`](../tests/test_feature_integration.py) `svc_module.emulator_status/ensure_emulator/...` | fixture 服务本地导入（localimport）路径，不覆盖诊断方法 |
| [`tests/test_install_pipeline.py:905`](../tests/test_install_pipeline.py) / [`tests/test_game_profiles.py:905`](../tests/test_game_profiles.py) `list_all_shortcuts_sync` | 被测方法是 `scan_installed_games()`（installed 域，仍在主类），与 `get_diagnostics` 无关 |
| [`tests/test_install_pipeline.py:774/811`](../tests/test_install_pipeline.py) `_launch_external` | 属 installed/launch 域 |
| [`tests/test_storage_cleanup.py`](../tests/test_storage_cleanup.py) / [`test_storage_options.py`](../tests/test_storage_options.py) / [`test_download_queue.py`](../tests/test_download_queue.py) / [`test_emulator_health.py`](../tests/test_emulator_health.py) | 直接测叶子模块，不经过 service → **0 diff** |
| [`tests/test_log_path.py:34/218`](../tests/test_log_path.py) `config.DEFAULT_LOG_FILE/LOG_FILE` | patch 的是 `config` 模块对象 → 新模块读 `config` 时同样生效 |
| [`tests/test_feature_integration.py:1084-1128`](../tests/test_feature_integration.py) | 直接 `import download_queue` 造数据，再调 `service.get_download_queue_stats()`；不 patch 模块属性 → 0 diff |
| `tests/test_service_safety.py` / `tests/sim/test_http_sim.py` 的 `async def get_diagnostics` 等 | 是测试自建 fake service stub，不是被测类 → 0 diff |
| [`tests/test_diagnostics.py:141`](../tests/test_diagnostics.py) `from tianyi_service import _describe_exception` | 属 1A 兼容面，1C 不动 |

### 5.3 契约测试新增（1C PR 必须带）

1. **`tests/test_service_contract.py` 增补**（该文件由阶段 0/1D 并行任务在工作区新建中，按它合入后的结构追加，**不要重写**）：
   - `FLOW_MODULES` 增加 `"diagnostics_flow.py": "DiagnosticsFlowMixin"`；
   - `CORE_MIXINS` 增加 `DiagnosticsFlowMixin`（`from diagnostics_flow import DiagnosticsFlowMixin`）；
   - `SERVICE_METHOD_GROUPS` 增加 `"diagnostics": ("get_diagnostics","run_diagnostics","export_diagnostics","export_diagnostics_to_downloads","_plugin_version","scan_storage_cleanup","clean_storage_cleanup","get_storage_options","get_download_queue_stats","list_download_queue","get_emulator_health","get_emulator_repair_plan")`；
   - `RPC_METHOD_PAIRS` 增加（diagnostics/storage 域）：`("diagnostics","run_tianyi_diagnostics","run_diagnostics")`、`("diagnostics","export_tianyi_diagnostics_file","export_diagnostics_to_downloads")`、`("diagnostics","get_tianyi_download_queue","get_download_queue_stats")`、`("diagnostics","get_tianyi_emulator_health","get_emulator_health")`、`("diagnostics","get_tianyi_emulator_repair_plan","get_emulator_repair_plan")`、`("storage","scan_tianyi_storage_cleanup","scan_storage_cleanup")`、`("storage","clean_tianyi_storage_cleanup","clean_storage_cleanup")`、`("storage","get_tianyi_storage_options","get_storage_options")`。
2. **新建 `tests/test_diagnostics_flow_mixin.py`**（仿 [`tests/test_mods_flow_mixin.py`](../tests/test_mods_flow_mixin.py)，仅 AST/属性断言，不实例化、不联网）：
   - `issubclass(TianyiService, DiagnosticsFlowMixin)` 且 MRO 含该 mixin；
   - 16 个方法名都 `callable(getattr(TianyiService, name, None))`（含 `_plugin_version`）；
   - AST：`diagnostics_flow.DiagnosticsFlowMixin` 恰好定义这 16 个方法；`tianyi_service.TianyiService` **不再定义**这 16 个名字（防两份实现漂移）；
   - AST：`diagnostics_flow.py` 的 import 不含 `tianyi_service`；
   - patch 面可解析：`callable(diagnostics_flow._find_steam_root)`、`callable(diagnostics_flow._tail_text)`、`diagnostics_flow.emulator_health is emulator_health`、`diagnostics_flow.download_queue is download_queue`、`diagnostics_flow.config is config`；
   - 体量预算：`diagnostics_flow.py` 行数 `< 1500`；`tianyi_service.py` 行数 `<= 14000`（1C 后 HEAD 路线为 13,724；1A/1D 已合入路线约 13,250，均满足；后续阶段再收紧）。

---

## 6. 执行步骤（严格顺序，含每步校验）

通用环境与"裸导入冒烟"命令（`pytest` 自带假 `decky`；裸 `python -c` 需自建，见下）：

```powershell
cd F:/app/freedeck/freedeckCY
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
# 冒烟导入（tianyi_service 依赖 decky；注入最小 fake decky，仅内存，不写盘）：
& $py -c "import sys, types, logging; sys.path.insert(0,'py_modules'); d=types.ModuleType('decky'); d.logger=logging.getLogger('smoke'); d.DECKY_PLUGIN_DIR='.'; d.DECKY_PLUGIN_SETTINGS_DIR='.tmp/smoke'; d.DECKY_PLUGIN_RUNTIME_DIR='.tmp/smoke'; d.DECKY_PLUGIN_LOG_DIR='.tmp/smoke'; d.DECKY_USER='deck'; sys.modules['decky']=d; import tianyi_service; print('import ok, class:', tianyi_service.TianyiService.__name__)"
```

| # | 步骤 | 校验 / 命令 |
| --- | --- | --- |
| 0 | **前置检查**：`git status --short` 确认 `tianyi_service.py` 没有其它 agent 的在途改动；确认 1A 的 5 个 helper 已就绪（§3.3）；确认 1D 已合入或不会被并发改动同文件 | 不满足就**暂停本任务**，在 Task/PR 里登记阻塞，不做"边等边切" |
| 1 | 记录本 PR 前基线：主文件行数 `N0`、全量 collect 数 `C0`，跑一次定向测试记录失败集合（Windows 预期 5 个环境失败，见 §7.3） | `(Get-Content py_modules/tianyi_service.py).Count`；`pytest --collect-only -q` |
| 2 | 跑 §1.3 重取行号，按方法名重建 A/B/C/D 四个删除区间，写入 PR 描述 | 输出与 §2 方法名顺序一致 |
| 3 | 新建 `diagnostics_flow.py`：文件头 docstring + import 区 + 空类 `class DiagnosticsFlowMixin:`；**立即接线**：`tianyi_service.py` 顶部 +1 行 `from diagnostics_flow import DiagnosticsFlowMixin`，类基类末尾追加 `DiagnosticsFlowMixin` | 上面的"冒烟导入"命令应输出 `import ok` 且 `issubclass(TianyiService, DiagnosticsFlowMixin)`（把该断言加进命令）；定向 266 例结果与基线一致（主类副本遮蔽，行为不变） |
| 4 | 迁 **D 段**（下载队列 4 + 模拟器健康 2 + 2 个分节注释）到新文件"# 4)" "# 5)" 分节；从主文件删除 | "冒烟导入"命令 + `pytest tests/test_feature_integration.py tests/test_emulator_health.py tests/test_download_queue.py -q` |
| 5 | 迁 **C 段**（诊断 6）到新文件"# 1)" 分节；从主文件删除 | `pytest tests/test_log_path.py tests/test_update_flow.py tests/test_plugin_import.py -q`；`test_diagnostics.py` 此时 patch 目标尚未迁移、结果不确定，**不作为本步 gate**（第 8 步统一迁移后再验） |
| 6 | 迁 **B 段**（`get_storage_options`）到"# 3)" 分节；迁 **A 段**（存储清理 3）到"# 2)" 分节；依次从主文件删除 | `pytest tests/test_storage_cleanup.py tests/test_storage_options.py tests/test_install_pipeline.py -q`；核对 §4.3 边界表 |
| 7 | 整理空行（每删除点恰好 1 个空行），**不动 import 区**（§4.6） | §4.3 边界自检命令 + `ruff`（若有） |
| 8 | 测试改动：`tests/test_diagnostics.py:27-28` 两行迁移 + 契约测试新增（§5.3） | `pytest tests/test_diagnostics.py tests/test_service_contract.py tests/test_diagnostics_flow_mixin.py -q`（迁移后 test_diagnostics 应转绿） |
| 9 | 全量校验：定向 266 例 + 全量 + collect 数对比 + 行数 ratchet + 结构校验（附录 B） | 见 §7 |
| 10 | 文档/CHANGELOG：`CHANGELOG.md` 增加条目；`docs/ARCHITECTURE*.md` / `DEVELOPMENT*.md` 中 `tianyi_service.py:NNNN` 行号引用改方法名锚点（REFACTOR_PLAN §3.8；相关行：[ARCHITECTURE.md:390/395/655/732/733/752/763/766/903](ARCHITECTURE.md) 等）；版本按仓库惯例 patch release | 文档零业务逻辑变化 |
| 11 | 提交（单个 commit，信息含 "patch 目标迁移清单" 2 行）→ PR → 回滚方式见 §10 | 只允许改：`py_modules/diagnostics_flow.py`（新）、`py_modules/tianyi_service.py`、`tests/test_diagnostics.py`、`tests/test_service_contract.py`、`tests/test_diagnostics_flow_mixin.py`（新）、docs/CHANGELOG |

---

## 7. 测试命令与基线

### 7.1 定向测试（拆分前后跑同一组，期望一致）

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
& $py -m pytest tests/test_diagnostics.py tests/test_storage_options.py tests/test_storage_cleanup.py tests/test_download_queue.py tests/test_emulator_health.py tests/test_log_path.py tests/test_update_flow.py tests/test_plugin_import.py tests/test_feature_integration.py tests/test_install_pipeline.py -q
```

- 8 个域相关文件 collect = **214**（`test_diagnostics` 7 / `test_storage_options` 10 / `test_storage_cleanup` 4 / `test_download_queue` 78 / `test_emulator_health` 86 / `test_log_path` 24 / `test_update_flow` 3 / `test_plugin_import` 2）；加 `test_feature_integration` 21 + `test_install_pipeline` 31 = **266**。
- 2026-12-07 工作区（Windows）实测：**5 failed, 261 passed**（5 个均为环境相关已知失败，见 §7.3）。
- 另跑契约：`pytest tests/test_service_contract.py tests/test_diagnostics_flow_mixin.py -q`。

### 7.2 全量

```powershell
$env:PYTHONPATH='F:/app/freedeck/freedeckCY/.dev;F:/app/freedeck/freedeckCY/.pydeps'
$env:TMP='F:/app/freedeck/freedeckCY/.tmp'; $env:TEMP=$env:TMP
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
& $py -m pytest -q
```

- collect 基线：HEAD v0.38.0 = **2,744**（取自 REFACTOR_PLAN §1.4 实测）；2026-12-07 并发工作区 = **2,853**（含 1A/1D 新增测试）。**以本 PR 执行前的实测 `C0` 为准**：PR 后 collect = `C0 + 新增契约测试数`，失败集合必须与 PR 前**逐条一致**（Windows 5 个环境失败）或全部转绿（Linux 目标平台）。

### 7.3 Windows 已知环境失败（v0.38.0 基线，**不是回归**；生产目标 Linux）

| 测试 | 原因 |
| --- | --- |
| `tests/test_storage_options.py::test_detect_external_mount` | 依赖 Linux 挂载表（`/proc` 类），Windows 探测为空 |
| `tests/test_storage_options.py::test_symlinked_mount_alias_deduped` | Windows 符号链接/挂载别名语义不同 |
| `tests/test_download_queue.py::test_state_file_private_valid_json_and_no_temp_files` | Windows 不保留 `0600`（实测 0666） |
| `tests/test_download_queue.py::test_corrupt_json_is_backed_up_and_falls_back_empty` | 同上，`0600` 断言 |
| `tests/test_install_pipeline.py::test_uninstall_preview_and_compatdata_cleanup` | compatdata 目录大小探测在 Windows 上为 0 |

> 1C 只搬 diagnostics/storage service 方法，不触碰上述叶子模块逻辑；失败集合不变即可判绿。

### 7.4 静态检查

```powershell
# 若本地有 .venv（Linux/WSL）：
#   make lint        # ruff check .（E9,F63,F7,F82）+ mypy task_center.py/service_common.py
# Windows 无 ruff 时，至少做等价自检：
$py='C:/Users/Administrator/.dsh/dsh-runtimes/dsh-primary-runtime/dependencies/python/python.exe'
& $py -c "import py_compile; py_compile.compile('py_modules/diagnostics_flow.py', doraise=True); print('py_compile ok')"
& $py -c "import ast; ast.parse(open('py_modules/diagnostics_flow.py',encoding='utf-8').read()); ast.parse(open('py_modules/tianyi_service.py',encoding='utf-8').read()); print('ast ok')"
```

- `diagnostics_flow.py` 的 `F82`（未定义名）靠 §3.2 导入清单保证：`Any/Dict/List/Mapping/Sequence/Tuple`、`aiohttp/decky/config/download_queue/emulator_health` 等一个不能漏。
- `service_common.py` 的 mypy 白名单不受影响（1C 不改它；若 1C PR 含 1A-5-helper 前置 commit，则按其约定过 mypy）。

### 7.5 结构/行数 ratchet 校验（附录 B 可脚本化）

- 主文件行数（PowerShell）：`(Get-Content py_modules/tianyi_service.py).Count` → 期望 `N0 - 616`（HEAD 路线 13,724）。
- 新文件行数：`< 1500`（预估 ≈660）。
- `git diff --name-only -- main.py py_modules/tianyi_http.py py_modules/__init__.py` → 空。
- 方法归属 AST 断言（附录 B）：主类与 `DiagnosticsFlowMixin` 的 16 个方法名不相交；新 mixin 恰好 16 个。
- 反向依赖断言：附录 B 的 AST 检查（`import tianyi_service` / `from tianyi_service import ...` → 0）；`TianyiService.` 类限定引用与 `isinstance(self, TianyiService)` 的 grep → 0 命中（docstring 里的"不反向导入 tianyi_service"说明文字不算）。

---

## 8. 风险与缓解

| # | 风险 | 等级 | 缓解 |
| --- | --- | --- | --- |
| 1 | **并发拆分**：1A 正在改 `tianyi_service.py` 模块级，1D 刚改社区块 → 行号漂移、同文件写冲突、误切 | **高** | 串行：1A/1D 合入后再执行 1C；执行前 `git status --short` 确认无第三方在途改动；用 §1.3 重取行号 + 方法名锚点；**禁止** `git checkout/reset/clean/stash`（任务规则） |
| 2 | **1A 未完成**：`service_common` 缺 5 个 helper，新文件无法合法 import | **高（阻塞）** | 先过 §3.3 检查命令；不满足则登记阻塞/等待，或加"1A-5-helper"前置 commit；**绝不** `from tianyi_service import` 或复制实现 |
| 3 | patch 目标漏迁（`test_diagnostics.py:27-28`） | 中 | 这 2 行不迁移时测试**可能仍偶然通过**（真实 `_tail_text` 读不到文件返回 `""`）→ 静默失去隔离；按 §5.1 迁移并人工确认 patch 后不再调用真实函数 |
| 4 | 删 `import emulator_health` 导致 `tests/test_feature_integration.py:687/689/721` `AttributeError` | 中 | §4.6 保守方案：`tianyi_service.py` 不删任何 import |
| 5 | 把跨域 `self._download_queue_state_path()` / `self._feature_bool()` 误改成模块函数/复制进新文件 | 中 | 保持 `self.` 原样；阶段 4 搬 localimport 后 MRO 仍解析；契约测试断言 `diagnostics_flow` 不 import local_import 实现 |
| 6 | 方法顺序/import 顺序引起 diff 噪音或 MRO 同名遮蔽 | 低 | 追加基类到末尾；附录 B 断言 mixin 间无同名方法 |
| 7 | `get_emulator_repair_plan` 形参名 `platform` 与模块 `platform` 混淆，误加/误删导入 | 低 | 方法体内 `platform` 全是形参；本域仅 `get_diagnostics` 用 `platform` 模块 |
| 8 | 诊断包 zip 内容/文件名变化（行为契约） | 低 | 纯搬迁，禁止改 README 文案/文件名/字段顺序；`tests/test_install_pipeline.py::test_export_diagnostics_zip` 守护 |
| 9 | 打包遗漏新模块 | 低 | `scripts/package.sh` 的 `PACKAGE_DIRS=(dist py_modules backend defaults)` 整目录复制，**无需改构建脚本**；后端拆分不需要重建 `dist/index.js` |
| 10 | Windows 5 个已知失败被误判为回归 | 低 | 失败集合（非计数）对比；生产目标 Linux |
| 11 | 新文件 >1500 行目标 | 极低 | 预估 ≈660 行；契约测试体量预算 |

---

## 9. 验收标准（DoD）

- [ ] **搬运完整**：`DiagnosticsFlowMixin` 恰好定义 §2 的 16 个方法，方法体与 S0 **逐字一致**（AST/`git diff` 抽查）；`TianyiService` 不再定义这 16 个方法。
- [ ] **主文件行数**：HEAD 路线 `14,340 → 13,724`（净 **-616**，删 617 + 加 1）；若 1A/1D 已合入，则 `PR 前实测 N0 → N0 - 616`，且 `≤ 14,000`。
- [ ] **无 API 变化**：16 个方法名/签名/返回结构不变；`main.py` 8 个 RPC、`tianyi_http.py` 4 个 handler、`update_flow.py:146` / `mod_profile_flow.py:144` 的 `self._plugin_version()` 全部照常；`main.py` / `tianyi_http.py` / `py_modules/__init__.py` **零 diff**；`from tianyi_service import ...` 既有 import 面不变（本域无 re-export 变更）。
- [ ] **`__init__` / 状态零改动**：不新增/删除状态；新文件只读 `self.store` / `self.plugin` / `self.catalog`。
- [ ] **跨域调用合法**：`_read_download_queue_snapshot` 仍 `self.` 调 localimport 域 2 方法；新文件无 `import tianyi_service`、无 `TianyiService.` 类限定引用、无 `isinstance(self, TianyiService)`。
- [ ] **测试**：`tests/test_diagnostics.py` 仅 2 行 diff（`:27-28`）；契约定补/新文件全绿；定向 266 例结果 = PR 前（Windows：5 known fails, 261 passed）；全量失败集合与 PR 前逐条一致。
- [ ] **静态检查**：`py_compile`/AST 通过；`ruff check`（若有）新文件 F82 零报错；mypy 白名单不受影响。
- [ ] **打包面**：`py_modules/diagnostics_flow.py` 会被 `scripts/package.sh` 自动打进插件包。
- [ ] **文档**：CHANGELOG 条目 + 文档行号引用改方法名锚点（可与 1A 文档一起做）。

---

## 10. 回滚

- 1C = **单个 commit、纯代码搬迁、无数据/状态格式变化** → `git revert <commit>` 即回到上一版（不得用 reset/checkout 破坏他人改动）。
- 回滚后仅需清 `__pycache__`（或删除 `py_modules/__pycache__` 下 `tianyi_service*.pyc`/`diagnostics_flow*.pyc`）并重启插件；无 feature flag、无兼容开关。
- 若 PR 拆成"搬 4 段 + 接线 + 测试"多个 commit，按逆序 revert。

---

## 附录 A：AST 行号重取 + 块边界脚本（只读）

```python
# python - < 本脚本（repo 根目录执行）
import ast
p = "py_modules/tianyi_service.py"
src = open(p, encoding="utf-8").read()
lines = src.splitlines()
tree = ast.parse(src)
cls = [n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "TianyiService"][0]
methods = {n.name: n for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
BLOCKS = {
    "A 存储清理": ["_storage_cleanup_paths", "scan_storage_cleanup", "clean_storage_cleanup"],
    "B 存储选项": ["get_storage_options"],
    "C 诊断": ["_plugin_version", "get_diagnostics", "_runtime_version_check", "run_diagnostics",
               "export_diagnostics", "export_diagnostics_to_downloads"],
    "D 队列+模拟器": ["_empty_download_queue_stats", "_read_download_queue_snapshot",
                      "get_download_queue_stats", "list_download_queue",
                      "get_emulator_health", "get_emulator_repair_plan"],
}
print("lines:", len(lines), "| class:", cls.lineno, "-", cls.end_lineno)
for label, names in BLOCKS.items():
    ns = [methods[n] for n in names]
    start, end = min(n.lineno for n in ns), max(n.end_lineno for n in ns)
    # D 段把分节注释算进去：向上吃掉连续的注释块
    i = start - 1
    while i >= 1 and (lines[i - 1].strip().startswith("#") or lines[i - 1].strip() == ""):
        if lines[i - 1].strip() == "" and i - 2 >= 0 and not lines[i - 2].strip().startswith("#"):
            break
        i -= 1
    start_with_comments = i + 1
    trailing_blank = 1 if end < len(lines) and lines[end].strip() == "" else 0
    print(f"{label}: methods {min(n.lineno for n in ns)}-{end}; 删除区间建议 "
          f"{min(n.lineno for n in ns) if label != 'D 队列+模拟器' else start_with_comments}-{end + trailing_blank} "
          f"({end + trailing_blank - (min(n.lineno for n in ns) if label != 'D 队列+模拟器' else start_with_comments) + 1} 行)")
```

> 输出用于 §4.3 的 4 个删除区间；D 段务必把块首 `# 4) 下载队列` 注释块与另一处 `# 5) 模拟器健康` 注释一起删（后者在删除区间内部，无需额外计算）。

## 附录 B：拆分后结构校验（只读，可直接贴 CI）

```python
import ast
MOVED = ["_plugin_version","get_diagnostics","_runtime_version_check","run_diagnostics",
         "export_diagnostics","export_diagnostics_to_downloads","_storage_cleanup_paths",
         "scan_storage_cleanup","clean_storage_cleanup","get_storage_options",
         "_empty_download_queue_stats","_read_download_queue_snapshot","get_download_queue_stats",
         "list_download_queue","get_emulator_health","get_emulator_repair_plan"]

def methods(path, cls_name):
    tree = ast.parse(open(path, encoding="utf-8").read())
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == cls_name)
    return {n.name for n in cls.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}

def imports_tianyi_service(path):
    tree = ast.parse(open(path, encoding="utf-8").read())
    for node in ast.walk(tree):
        if isinstance(node, ast.Import) and any(a.name == "tianyi_service" for a in node.names):
            return True
        if isinstance(node, ast.ImportFrom) and node.module == "tianyi_service":
            return True
    return False

main = methods("py_modules/tianyi_service.py", "TianyiService")
flow = methods("py_modules/diagnostics_flow.py", "DiagnosticsFlowMixin")
assert flow == set(MOVED), flow ^ set(MOVED)              # 新 mixin 恰好 16 个方法
assert not (main & set(MOVED)), main & set(MOVED)          # 主类不再定义这 16 个
assert not imports_tianyi_service("py_modules/diagnostics_flow.py")  # 无反向 import
print("structure ok; tianyi_service.py lines:",
      len(open("py_modules/tianyi_service.py", encoding="utf-8").read().splitlines()))
```

