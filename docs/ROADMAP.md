# FreedeckCY 后续路线图（ROADMAP）

> [English](ROADMAP.en.md) | 中文

> 本文件列出本仓库在 **2026-11 三轮工程补全 + v0.1.1 四件套 + v0.2.0 目录/封面 + v0.3.0 全量数据/平台筛选 + v0.3.1 分类清洗/数据体检 + v0.4.0 DroidDeck 适配 + v0.5.0 第一梯队 + v0.6.0 GBA 闭环 + v0.7.0 模拟器注册表 + v0.8.0 自动云存档 + v0.9.0 模拟器六平台 + v0.10.0 模拟器全部在线下载 + v0.11.0 十平台 + 架构能力矩阵 + v0.12.0 模拟器 BIOS/固件部署 + v0.13.0 仓库游戏提交 + v0.14.0 百度网盘官方 OpenAPI + v0.14.1 3DS SteamOS 兼容修复 + v0.15.0 模拟器存档纳入云存档 + v0.16.0 模拟器存档恢复/按游戏拆分/PS1 多碟 + v0.17.0 百度扫码/Cookie 主链路 + v0.18.0 扫描已安装/扫码诊断 + v0.19.0 SD 卡选择 + v0.20.0 原生游戏库 + v0.21.0 扫描迁移/自动补 Steam + v0.22.0 诊断自检 + v0.23.0 原生库兜底/QR 超时 + v0.24.0 返回修复 + v0.25.0 时长隔离 + v0.26.x 架构拆分/稳定性 + v0.27.0–v0.27.20 游戏库视觉重构/手柄触控/详情与筛选对齐之后**（v0.1.1 落地 compatdata 清理与 `7z t` 校验；v0.2.0 平台字段/封面缓存/分类筛选；v0.3.0 全量目录与平台筛选 UI；v0.3.1 分类清洗 + 数据体检 CI；v0.4.0 Android/ARM64 的 DroidDeck 适配；v0.5.0 目录浏览/分页/排序/已安装页签/诊断导出/更新检查；v0.6.0 GBA 模拟器闭环；v0.6.1/v0.6.2 远程 JSON 目录；v0.7.0 通用模拟器注册表 + PSP/NDS；v0.8.0 Ludusavi + gamewatch 自动云存档；v0.9.0 模拟器扩到 PS1/FC/MD；v0.10.0 模拟器全部在线下载、插件包不集成；v0.11.0 补齐 3DS/PS2/PS3/Switch、10 平台 + 架构白名单；v0.12.0 模拟器 BIOS/固件部署 + portable 配置；v0.13.0 仓库游戏提交（Issue/PR → 目录）；v0.14.0 百度网盘官方 OpenAPI；v0.14.1 3DS（Azahar）SteamOS 兼容修复（优先官方 Flatpak）；v0.15.0 模拟器存档纳入云存档上传；v0.16.0 模拟器存档恢复 + 按游戏拆分 + PS1 多碟 m3u；v0.17.0 百度网盘改为扫码/Cookie 主链路（OpenAPI 可选回退）；v0.18.0 扫描已安装游戏 + 百度扫码错误诊断；v0.19.0 下载/安装目录支持 SD 卡选择；v0.20.0 Decky 原生游戏库（不再依赖网页）；v0.21.0 扫描已安装移到设置 + 自动补 Steam 快捷方式；v0.22.0 诊断自检 + 一键诊断包；v0.23.0 原生库兜底 + 百度扫码点击反馈/超时；v0.26.51 移除 UI 版本标识；v0.24.0 原生库返回/关闭修复；v0.25.0 Steam 原有游戏不再显示插件时长块）值得继续做、以及明确不建议做的方向。当前版本 **v0.58.28**。它不是承诺，也不绑定版本；各项给出现状、动机、代价与验收标准，方便二次开发者按需领取。

> **当前状态（v0.58.28）**：Decky 原生游戏库已完成封面网格/Hero/分类货架/详情页/骨架屏改版；搜索、筛选、更新按钮、详情操作栏均已对齐；顶部工具栏单行；分类货架白条隐藏；最左/最右卡片焦点环与顶部安全区完整；D-pad/左摇杆、A/B、L1/R1、L2/R2、触控板/触摸滚动已接入。安装可靠性补齐：已安装校验/修复、全量体检、失败任务诊断与自动/手动换源、安装前环境自检（设置「环境」页 + 安装确认弹窗）、Range 续传探测（恢复时先探测，不支持则隔离半成品重下）、失败任务批量重试（QAM「全部重试」）、插件内一键更新、存储清理中心、体检/校验直接重装、详情页评论/点赞/点踩（共享 + 离线队列）、社区治理（举报/封禁/管理面板）、收藏/最近/隐藏、批量安装、游戏启动配置中心、启动配置社区分享、本地导入、Save Vault、备份迁移、环境健康、游玩统计、配置评分与本地 Mod 管理器（完整生命周期）。v0.37.0 新增原生任务中心（任务页签、单任务与批量操作）与可配置日志路径（`FREEDECKCY_LOG_FILE`）；任务进度在 QAM 主页与原生游戏库「任务」页签均可查看；旧本地网页库仅桌面调试/回退；独立 Web 提交/管理系统不在本仓库。工程侧 v0.38.0 拆分 Mods 域（91 方法 / 2,732 行，主文件 17,130 → 14,340 行），v0.39.0 拆分 Community 域（20 方法 / 442 行，主文件 14,340 → 13,866 行），公共 RPC/HTTP 契约不变。**v0.47.0~v0.48.0** 纯 Python 云上传/分享解析成为默认（默认 Release 无 node，约 10.9MB）；**v0.49.0** 安装完成可选自动重启 Steam；**v0.50.0~v0.51.0** 目录 CSV 手动导入/回滚；**v0.52.0~v0.54.0** i18n 与发布加固、目录 HTTP 默认关闭；**v0.55.0~v0.58.26** 已安装游戏更新检测与一键更新（目录指纹基线，旧记录首次只建基线；更新即重新下载覆盖安装并进入原生任务中心，支持单个/全部更新）、后台自动检查、更新结果通知与从 CHANGELOG 生成 Release 说明。Web 侧当前 **1.84.0**：公共配置发现页/API 与配置评分/热门排序，管理员操作审计日志（筛选 + CSV 导出）、数据备份（手动 zip + 每日自动备份保留最近 7 份 + 升级备份保留最近 5 份）、备份只读校验与存储概览；链接健康中心、服务端自动定时检查与内置 checker（1.81.0–1.84.0）。
>
> 背景：上游作者已停止维护，`main` 只是早期版本，**上游 Freedeck** Releases 的百度网盘 / 模拟器 / 资源池实现不在本仓库；本仓库已有独立的百度/模拟器实现，仅“资源池”未移植（见 [ARCHITECTURE.md](ARCHITECTURE.md) §2）。
>
> ⚠️ 合规提示：本项目分发的资源链接来自互联网，属于盗版资源分发，违反云盘服务条款并涉及版权风险。本路线图只讨论**工程改进**，不建议部署使用，更不建议扩大资源分发能力。
>
> **已落地（历史沿革；当前状态见顶部摘要）**：v0.1.1 —— 卸载可选回收 Proton 前缀（§9.2）、`7z t` best-effort 校验 + 自动重下（§9.4）、失败任务「重试」、`make doctor`；v0.2.0/v0.3.0 —— 目录平台字段 + `cover_index.csv` + 封面磁盘缓存 + **全量目录（7084 条 / 11 平台）+ 平台/分类双筛选 UI**（§9.6）；v0.3.1 —— 分类清洗（606 行，「模拟器」606 条）+ `validate_catalog --strict` 进 CI；v0.4.0 —— **DroidDeck（Android/ARM64）适配**：ARM64 运行时/ARM Proton 解析/双 Steam 根/`PACKAGE_ARCH` 打包（见 [DROIDDECK.md](DROIDDECK.md)，尚未真机验证）；v0.5.0 —— **第一梯队**：目录浏览/分页/排序、已安装页签（启动/打开目录/卸载）、诊断 JSON+zip 导出（脱敏）、GitHub 更新检查（1 h 缓存）；v0.6.0 —— **GBA 模拟器闭环**：内置 mGBA AppImage、分享分页找 ROM、启动脚本 + 原生 Steam 快捷方式（不写 Proton）；v0.6.1/v0.6.2 —— **远程 JSON 目录**：`FREEDECKCY_CATALOG_JSON` 读本地/HTTP JSON（远程缓存 6 h、失败回退 CSV，默认关闭）；v0.7.0 —— **通用模拟器注册表**：`EmulatorSpec` 接入 GBA/PSP/NDS，GBA 内置、PSP/NDS 首次安装按需下载官方 AppImage，启动脚本按平台参数生成；v0.8.0 —— **自动云存档**：内置 Ludusavi 清单（53,549 游戏）+ gamewatch 进程检测，游戏退出后只上传该游戏（30 s 防抖、指纹去重 reason=unchanged、设置 `cloud_save_auto_upload` 默认开）；v0.9.0 —— **模拟器扩到 6 平台**：PS1（DuckStation，需自备 BIOS，安装时复制到 DuckStation 目录）、FC/MD（Mesen2，共享缓存、zip 内可执行文件）；v0.10.0 —— **模拟器全部在线下载**：删除 `fetch_emulator.sh`/`make emulator-runtime` 与包内 mGBA，6 个平台（含 GBA）首次安装都从官方 release 下载，包体积约 68MB→45MB，离线可手动预置缓存；v0.11.0 —— **10 平台 + 架构能力矩阵**：新增 3DS（Azahar）/PS2（PCSX2）/PS3（RPCS3）/Switch（Eden）；3DS/PS2/PS3 仅 x86_64，aarch64 上目录白名单自动隐藏（条目/筛选条不出现）；Switch 有 x64/arm64 双包；PS2 BIOS 复制到 PCSX2 两处目录，3DS/PS3/Switch 给 setup 提示；v0.12.0 —— **BIOS/固件部署 + portable 配置**：新增 `emulator_setup.py`，把 `bios/<platform>/`（含压缩包）部署到模拟器目录，写 DuckStation/PCSX2 INI 与 mGBA/PPSSPP 全屏，RPCS3 自动 `--installfw`；部署消息并入安装完成消息；v0.13.0 —— **仓库游戏提交**：Issue 表单 + `submissions/*.json` PR，`submission.py` 校验/兼容平台别名/拒绝重复 shareCode，`merge_submissions.py` 合并进目录 CSV 并归档 `submissions/merged/`；网页库「提交游戏」按钮、CI 校验、`make validate-submissions`；v0.14.0 —— **百度网盘官方 OpenAPI**：OAuth oob 授权 + token 自动刷新、公开分享转存 `/FreedeckTmp`、dlink 下载（专用 Referer/UA）、安装后清理；`provider/share_ctx` 任务分流（v0.17.0 起改为扫码/Cookie 主链路，OpenAPI 退为可选回退；不做 CDP）；仓库提交/目录支持百度（`server=b`）；v0.14.1 —— **3DS SteamOS 兼容修复**：Azahar AppImage 有上游 #127/#953 问题，SteamOS 3.9.5 优先 Flathub `org.azahar_emu.Azahar`（自动 remote-add/install，失败回退 AppImage）；3DS wrapper 强制 XWayland；已有 3DS 快捷方式后台自动重写（无需重装）；system files 增 Flatpak 数据目录；v0.15.0 —— **模拟器存档纳入云存档**：新增 `emulator_saves.py`，10 平台标准/portable/Flatpak 目录发现存档；GBA/FC/MD/NDS 单游戏按 ROM 匹配，PSP/PS1/PS2/3DS/PS3/Switch 共享目录按签名去重；设置 `cloud_save_include_emulators` 默认开（当时只上传；恢复在 v0.16.0 落地）；v0.16.0 —— **模拟器存档恢复 + 按游戏拆分 + PS1 多碟**：`restore_roots`/`build_restore_targets` 白名单恢复（同机原父目录/跨机首根、冲突确认、`*.freedeckcy-bak-*` 备份）；PSP/PS3 用 PARAM.SFO、3DS 用 NCSD title id 拆分（PS1/PS2/Switch 仍共享）；PS1 `.m3u` 优先，多 `.cue/.chd` 自动生成 `freedeckcy-multidisc.m3u`；v0.17.0 —— **百度扫码/Cookie 主链路**：Passport 二维码（`getqrcode` → `unicast` → `qrbdusslogin`）换 `BDUSS/STOKEN/PTOKEN`，Cookie 存 `state.json` 的 `baidu_login`；安装优先 Cookie、OpenAPI 可选回退；任务 aria2 带百度 Cookie/Referer/UA；**不接 CDP/网页逆向**；v0.18.0 —— **扫描已安装 + 扫码错误诊断**：`scan_installed_games()` 扫安装目录一层、按目录名匹配目录条目、回填 appid/模拟器 ROM；网页库「扫描已安装」按钮 + `POST /api/tianyi/installed/scan`；百度扫码补 BAIDUID CookieJar、HTTP 状态/错误原因（不再一直 waiting）；v0.19.0 —— **SD 卡选择**：新增 `storage_options.py` 解析 `/proc/mounts`，识别 `/run/media`（SteamOS SD）与 `/storage`（DroidDeck）等可写挂载，QAM「路径」页一键切换下载/安装目录，给出建议子目录与剩余容量；v0.20.0 —— **Decky 原生游戏库**：QAM 路由 `LibraryPage`（`/freedeckcy/library`），游戏库/已安装/刷新 Tab、搜索 + 平台/分类/排序下拉、20 条/页分页、安装确认与已安装启动/目录/卸载/扫描；全部走 callable，不依赖网页/本地 HTTP；网页库保留备用；v0.21.0 —— **扫描迁移 + 自动补 Steam**：「扫描已安装游戏」移到 QAM 设置 → 安装；`scan_installed_games()` 查重后自动补建 Steam 快捷方式（PC 找 exe、模拟器生成 wrapper，不自动下载），第二遍补已有记录，返回 `steam_added`/`steam_recovered_count`/`shortcut_error`；v0.22.0 —— **诊断自检 + 一键诊断包**：QAM 设置「诊断」页运行自检（插件/目录/runtime/Steam/存储/网络/百度 QR/任务/日志，ok/warn/fail/skip + fix），导出 zip 含 `self-check.json` 到下载目录（0600）；v0.23.0 —— **原生库兜底 + QR 超时**：QAM「游戏库」改为 `showModal(<LibraryPage />)` 优先、失败才走全屏路由；主页/库页加 `QAM 原生 UI v0.23.0`/`原生 UI · v0.23.0` 标识；百度扫码点击立即 toast，前后端超时（20s/12s、15s）与 `Baidu QR` 日志；v0.24.0 —— **返回/关闭修复**：`LibraryPage` 支持 `onClose`（modal 关闭），route 模式 `Navigation.NavigateBack()`；顶部 sticky 栏「返回/Steam 库/刷新」+ 标题栏「返回」；「Steam 库」走 `Router.NavigateToLibraryTab()`；v0.25.0 —— **时长隔离**：`LibraryTimeBlock` 只在 `managed===true` 渲染，未匹配直接 `return null`；后端先 AppID 再标题匹配，未匹配返回 `managed=false` 且不查 HLTB；v0.26.x —— 后端架构拆分（`update_flow` 等）与稳定性修复；v0.27.0–v0.27.20 —— 游戏库视觉重构（封面网格/Hero/分类货架/骨架屏/详情页）、QAM 布局与顶栏/搜索/筛选/更新按钮对齐、焦点环/安全区/横向滚动、Steam Deck 手柄与触控板全面适配。

---

## 优先级总览

| # | 事项 | 优先级 | 预估 | 一句话收益 |
|---|---|---|---|---|
| 1 | 拆分 `tianyi_service.py` | P0（工程健康） | ✅ 完成（v0.46.0） | 主文件 17,130 → **1,004 行**，<1,500 目标达成 |
| 2 | CI 增加 `ruff` / `mypy` | P0（最小基线 ✅ v0.37.1，扩大覆盖待做） | 中 | 高置信度 ruff + mypy 白名单已落地；扩大规则/类型覆盖待做 |
| 3 | 云存档 plan/apply 与 HTTP handler 测试 | ✅ P1 已完成（v0.46.0） | 中 | 52 个 plan/apply 用例 + 10 个 HTTP handler 契约测试 |
| 4 | 去掉 node 依赖（纯 Python 实现） | ✅ 完成（v0.48.0） | 中 | 纯 Python 云上传/分享已落地，默认 Release 已切无 node（约 10.9MB），Node 仅回退（`FREEDECKCY_CLOUD_IMPL`） |
| 5 | release 自动化工作流 | ✅ 完成（v0.37.1；v0.48.0 起默认无 node） | 小 | tag 触发 GitHub Release，产出 x86_64/aarch64 zip + sha256 |
| 6 | ~~资源清单更新机制~~ ✅（手动导入 v0.50.0 / 回滚 v0.57.0） | ~~P2~~ | 中 | 校验/备份/原子替换 + 回滚；服务器目录更新带 Ed25519 验签 |
| 7 | ~~诊断页~~ ✅（v0.22.0） | ~~P2~~ | ~~中~~ | 用户能自助定位"为什么装不上"——已落地 QAM「诊断」页 |
| 8 | ~~i18n（前端）~~ ✅ 部分完成（v0.28.14） | ~~P2~~ | 中 | 中英文可切换（首次选择 + localStorage + 集中词表）；Python 错误消息未错误码化 |
| — | 移植 release 的资源池 / 上游专有实现 | **明确不做** | — | 百度/模拟器已独立实现；资源池合规与维护风险大于收益 |

> 另有 9 项来自作者 v0.6 的候选能力（Range 探测、`7z t`、SQLite 任务库、模拟器等），按"性价比 + 工作量"排序见 **§9**；其中明确不采纳的方案见 **§10.2**。

---

## 1. 拆分 `tianyi_service.py`（P0 ✅ 完成，当前 **1,004 行**）

**现状**：拆分已在 v0.46.0 完成——`py_modules/tianyi_service.py` 从 17,130 行降到 **1,004 行**；Mods/Community/Diagnostics/Install/Cloud/Login Capture/Login/Catalog/Cover/Panel/Tasks/Installed/Playtime/Library/Local Import/Profiles/Save Vault 等域均已迁出，主类只保留编排与状态持有；后续只需按需继续压缩 `maintenance_tick` 等长函数的内部编排。

**为什么**：巨型类导致改动风险高、review 困难、测试只能整体起实例；第二轮的"分组安装 / 重启恢复"是在这个文件里继续叠加的，再拖延拆分成本只会更高。

**代价**：大规模搬迁有回归风险，需要分阶段、保持对外接口不变；短期内 diff 很大；需要同步更新文档里全部 `tianyi_service.py:行号` 引用。

**验收标准**：

- 拆出至少 4 个模块（建议：`install_flow.py`、`cloud_save_flow.py`、`login_flow.py`、`playtime.py`），`TianyiService` 只做编排与状态持有；
- `main.py` / `tianyi_http.py` 的调用面不变（RPC 与 HTTP 契约不动）；
- `make test`（当前 4754 个用例）保持全绿，新增用例覆盖搬迁后的模块（原生库为前端构建验证）；
- 单个 Python 文件 < 1500 行；`docs/ARCHITECTURE.md` 的引用与模块图同步更新。

**涉及文件**：`py_modules/tianyi_service.py`、`py_modules/tianyi_http.py`、`docs/ARCHITECTURE.md`。

---

## 2. CI 增加 `ruff` / `mypy`（P0；最小基线已落地）

**现状**：v0.37.1 起 CI 已有 ruff（`E9/F63/F7/F82`）+ mypy 白名单（`py_modules/task_center.py` / `py_modules/service_common.py`）与本地 `make lint`；但规则集与类型覆盖仍很窄，扩大范围仍是待做项（`ARCHITECTURE.md` P2-21）。

**为什么**：代码里大量 `Any` / 动态字典，且 `decky` 是注入模块；引入静态检查能在不改行为的前提下拦住未定义名、拼写错误和类型漂移（例如未定义变量、漏 import、未使用变量这类问题正是 ruff 能直接抓到的）。

**代价**：要先消化存量告警，不能一次全开；`decky` 需要 stub（仓库根已有 `decky.pyi` 可复用）；`aiohttp` / 动态 JSON 需要局部 `Any` 或忽略规则；建议按"先 ruff、后 mypy 渐进"推进。

**验收标准**：

- CI 增加 `ruff check` 步骤：首版可只启用高置信规则集（如 `E9,F63,F7,F82` + 未使用 import），基线 0 error；
- CI 增加 `mypy` 步骤：先只检查 `py_modules/` 中已标注类型的模块，允许 `--ignore-missing-imports`，用渐进白名单，不要求一次全绿；
- 本地 `make lint`（新增目标）与 CI 命令一致；
- 文档（DEVELOPMENT.md 提交前检查清单）同步更新。

**涉及文件**：`.github/workflows/ci.yml`、`Makefile`、`docs/DEVELOPMENT.md`、`pyproject.toml`（新增）。

---

## 3. 云存档 plan / apply 与 HTTP handler 测试（P1 ✅ 完成（v0.46.0））

**落地实现（v0.46.0）**：

- `tests/test_cloud_save_plan_apply.py`：52 个 plan/apply 用例——`plan_cloud_save_restore` 的正常路径推断、manifest 路径逃逸（`../`）拒绝、冲突计数、`selected_entry_ids` 过滤；`apply_cloud_save_restore` 的覆盖前备份命名 `*.freedeckcy-bak-<时间戳>`、失败时已恢复文件计数、playtime 取较大值合并；
- `tests/test_http_handlers.py`：10 个 HTTP handler 契约测试——`handle_cloud_save_*` / `handle_install_*` 的正常与错误响应（含 4xx/5xx 与脱敏字段）；
- 全部离线可跑（构造 manifest/临时目录/假 7z 与下载器、aiohttp 测试客户端，不联网、不写真实 Steam 目录）。

**剩余 / 边界**：plan/apply 的真实账号+真实存档兼容性仍靠手工 UI 验证；不覆盖 Steam 云与游戏自身同步逻辑。

**涉及文件**：`tests/test_cloud_save_plan_apply.py`、`tests/test_http_handlers.py`、`py_modules/cloud_save_restore_flow.py`、`py_modules/tianyi_http.py`。

---

## 4. 去掉 node 依赖（P1 ✅ 完成（默认 Release 无 Node））

**落地实现（v0.47.0 / v0.48.0）**：

- 分享解析与云存档上传 / 列版本 / 下载默认走纯 Python：`py_modules/cloud_crypto.py`（仅标准库的 AES-128-ECB、RSA PKCS#1 v1.5、MD5 / `md5Signature`、HMAC-SHA1，NIST/RFC 向量对拍）、`tianyi_cloud_upload.py`（签名头、AES 参数、RSA 加密、10 MB 分片与 `sliceMd5`）、`tianyi_share_resolver.py`（分享链接解析与 JS 兼容信封）；`py_modules/node_fallback/*.js` 保留为回退（分享解析的 Node 兜底为只读，云上传仍可用 Node 实现）；
- `tianyi_client.resolve_cloud_impl()` 读 `FREEDECKCY_CLOUD_IMPL=auto|python|node`（别名 `py` / `js` / `javascript`；空或非法值回退 `auto`）：`auto` 纯 Python 优先——上传写操作仅在 Python 模块不可用时回退 Node，分享解析（只读）在 Python 解析失败时也会回退 Node；`python` 完全不碰 Node；`node` 走旧实现；
- Node 定位顺序：`FREEDECKCY_NODE_BIN` → 包内 `defaults/runtime/node/<arch>/bin/node` → 系统 PATH；默认/`python` 模式下诊断里的 node 缺失只 warn，`FREEDECKCY_CLOUD_IMPL=node` 时仍按必需检查；
- 默认 Release 切无 node：`.github/workflows/release.yml` 的 package job 固定 `RUNTIME_ONLY=aria2,7z`，zip 内必需 aria2c/7zz 并**显式拒绝** node 目录，默认包约 55.8MB → **10.9MB**；本地 `make runtime` / `make package` 默认仍带 node（便于开发与回退）；
- 无 node 包门禁：CI 新增 `package-no-node` job（`RUNTIME_ONLY=aria2,7z` 打包），用 `scripts/verify_no_node_package.py` 校验 zip 不含 `defaults/runtime/node`、纯 Python 云模块齐全，并在 **PATH 无 node** 的子进程里离线冒烟 `tianyi_cloud_upload.run_action` 与分享解析的错误信封；
- 真机验证工具：`python3 scripts/cloud_smoke.py check|list|upload|download`（`make cloud-smoke`；`--impl auto|python|node`、`--cookie-file` / `FREEDECKCY_COOKIE`，见 [CLOUD_SMOKE.md](CLOUD_SMOKE.md)）；
- 测试：`tests/test_cloud_crypto.py`、`tests/test_cloud_upload_py.py`、`tests/test_share_resolver_py.py`、`tests/test_cloud_impl_switch.py`、`tests/test_packaging_runtime.py`（离线可跑）。

**仍未做 / 边界**：真机账号上传冒烟需人工执行（脚本/步骤见 CLOUD_SMOKE.md）；`scripts/check_release.py` 的全量本地预检（不带 `--skip-runtime`）仍按旧口径要求 node，发布 CI 用 `--skip-runtime` 跳过；`FREEDECKCY_CLOUD_IMPL=node` 只在带 node 的构建/环境可用。

**涉及文件**：`py_modules/tianyi_client.py`、`py_modules/cloud_crypto.py`、`py_modules/tianyi_cloud_upload.py`、`py_modules/tianyi_share_resolver.py`、`py_modules/node_fallback/*.js`、`scripts/fetch_runtime.sh`、`scripts/package.sh`、`scripts/cloud_smoke.py`、`scripts/verify_no_node_package.py`、`.github/workflows/release.yml`、`.github/workflows/ci.yml`、`docs/CLOUD_SMOKE.md`、`docs/DEVELOPMENT.md`。

---

## 5. release 自动化工作流（✅ v0.37.1 已落地）

**现状**：发布已改为 tag 驱动（v0.37.1）：推送 `v*` tag 触发 `.github/workflows/release.yml`，流水线依次执行 pytest + 发布预检 + ruff/mypy、`pnpm build`、x86_64/aarch64 分别下载运行时（aria2/7z）并校验、打包并检查 zip 结构、创建 GitHub Release 并上传两个 zip 与 `.sha256`；v0.48.0 起 package job 固定 `RUNTIME_ONLY=aria2,7z`（默认无 node），并显式拒绝 zip 内出现 node 目录。本地可用 `python3 scripts/check_release.py`（`--skip-runtime` / `--zip`）做发布前预检。

**已落地文件**：`.github/workflows/release.yml`、`Makefile`、`scripts/package.sh`、`scripts/zip_dir.py`、`scripts/check_release.py`、`tests/test_check_release.py`。

**仍未做 / 边界**：运行时二进制仍依赖外网下载（aria2/7z，需 CI 网络）；发布说明用 GitHub 自动生成，未做自定义模板；产物未做签名（只有 sha256）；`check_release.py` 全量本地预检（不带 `--skip-runtime`）仍按旧口径要求 node。

**涉及文件**：`.github/workflows/`、`Makefile`、`scripts/package.sh`、`scripts/check_release.py`、`docs/DEVELOPMENT.md`。

---

## 6. 资源清单更新机制（P2 ✅ 手动导入 v0.50.0 / 回滚 v0.57.0）

**现状（v0.57.0 后）**：资源清单默认仍随插件分发（`defaults/tianyi_catalog/*.csv`），但已不再只能改仓库重发版：

- **服务器目录更新**（v0.26.19 / 验签 v0.26.24）：设置「目录服务器 CSV 地址」或 `FREEDECKCY_CATALOG_CSV_URL` 指定 CSV（未填用内置地址），启动时自动检查；用 ETag / Last-Modified + SHA256 判断变化，比对 `catalog.csv.sig`（Ed25519 内置公钥）验签，失败保留旧目录；替换前保留 `catalog.csv.bak-<时间戳>`；
- **手动导入本地 CSV**（v0.50.0）：QAM 设置 → 路径 → 游戏目录填写本地 CSV 路径 → 「校验并导入本地目录」；校验表头（`game_id/title/down_url/openpath`）、每行标题与分享链接域名、`game_id` 唯一、有效条目 ≥ 10、文件 ≤ 64MB → 备份旧清单 → 临时文件 + `os.replace` 原子替换状态目录 `catalog.csv` → 立即重载；失败时旧清单保持不变；RPC `import_tianyi_catalog_csv(path, dry_run=False)`，HTTP `POST /api/tianyi/catalog/import`；
- **回滚**（v0.57.0）：读取最近一份 `catalog.csv.bak-<时间戳>`，重校验后原子恢复；回滚前把当前清单另存 `catalog.csv.before-rollback-<时间戳>`；服务器目录更新与手动导入共用同一套备份，二者都可回滚；RPC `rollback_tianyi_catalog`，HTTP `POST /api/tianyi/catalog/rollback`；
- **健壮性硬化**：拒绝“导入源就是当前目录文件”（含符号链接/硬链接指向同一文件，dry-run 也拒绝）；`catalog.csv.bak-*` 与 `catalog.csv.before-rollback-*` 各保留最近 5 份；备份/原子替换不跟随符号链接；替换后重载失败会自动恢复旧目录，保证“导入/回滚失败不破坏当前清单”；
- 更新过程有日志与 QAM 结果提示；不引入后台常驻网络请求（服务器目录仅在启动/手动触发时检查）。

**为什么**：分享链接会失效/换提取码，而清单是插件的核心数据；手动导入 + 可回滚能显著降低维护成本，又不需要扩大自动分发面。

**代价 / 边界**：导入只校验结构与链接域名，不验证资源可下载性；回滚只回最近一份备份（备份最多各保留 5 份）；手动导入清单存插件状态目录（不写仓库 `defaults/`），不会随插件升级被覆盖；服务器更新仍只认内置/设置的服务地址与 Ed25519 签名，不接受任意第三方 URL，避免“远程下发任意链接”的攻击面。

**验收标准（务实版，已完成情况）**：

- ✅ 手动导入本地 CSV：校验表头/域名/重复 `game_id` → 备份 → 原子替换 → 保留旧版备份；
- ✅ 回滚：最近一份 `catalog.csv.bak-*` 校验后恢复，回滚前保留 `before-rollback` 副本；无备份/坏备份报错且不动当前清单；
- ✅ 更新过程有日志与 UI 结果提示；无后台常驻网络请求；默认行为仍是随包分发；
- ⚠️ 未按原方案做“用户自定义固定 URL + sha256 自动拉取”：服务器目录走 Ed25519 验签 + 备份，不接受任意 URL；
- ✅ 测试：`tests/test_catalog_import.py`（dry-run、原子替换+重载、备份、校验失败、缺失文件、回滚、无备份/坏备份）与 `tests/test_catalog_import_hardening.py`（备份上限、符号链接、导入源等于当前文件、重载失败恢复）。

**涉及文件**：`py_modules/catalog_flow.py`、`py_modules/tianyi_service.py`、`py_modules/tianyi_http.py`、`main.py`、`src/index.tsx`、`defaults/tianyi_catalog/`、`tests/test_catalog_import.py`。

---

## 7. ~~诊断页~~（✅ v0.22.0 完成）

**现状**：QAM 设置页新增「诊断」Tab——「运行自检」调 `run_tianyi_diagnostics`（`run_diagnostics()`，返回 summary + 每项 label/status/detail/fix），「导出诊断包」调 `export_tianyi_diagnostics_file`（写下载目录 0600 zip）；HTTP `POST /api/tianyi/diagnostics/run` 仍保留；原有的 `GET /api/tianyi/diagnostics` + `/diagnostics/export`、`make doctor` 继续可用。

**检查项**：插件版本/目录、state 目录可写/权限、下载/安装目录可写/剩余空间（<2GB warn）、aria2c/7zz/node 可执行+版本、目录条数/平台/封面、Steam root+快捷方式数、SD/外置挂载、天翼网络、百度 QR（只输出 sign 长度）、任务失败/已安装、日志错误行数。

**验收标准（已完成情况）**：

- ✅ QAM 图形化自检（无需浏览器/本地网页），显示 ok/warn/fail/skip + fix；
- ✅ 导出 zip 含 `diagnostics.json`/`self-check.json`/`log-tail.txt`/`README.txt`，写到下载目录（0600）；
- ✅ 脱敏：cookie/token 替换、HOME→~；百度 QR 不输出 sign/cookie；
- ✅ `tests/test_diagnostics.py` 覆盖 `include_network=False` 的结构；
- ✅ DEVELOPMENT.md 增「诊断」排障流程（§6.15）。

**剩余（未做）**：日志在线查看、诊断包自动上传（issue 附件）等增强。

**涉及文件**：`py_modules/tianyi_service.py`、`main.py`、`src/index.tsx`、`tests/test_diagnostics.py`、`docs/`。

---

## 8. i18n（P2 ✅ 前端双语已落地（v0.28.14）；后端错误码化未做）

**现状**：QAM/设置页/原生游戏库/详情页已支持 中文 / English 切换；首次打开 QAM 且无语言记录时先弹语言选择，选择持久化在 `localStorage["freedeckcy.language"]`（`zh`/`en`）；语言入口在 QAM 主页与设置页各一处，切换后立即翻译/恢复。实现：`src/i18n.ts`（`getLanguage` / `hasLanguage` / `setLanguage` / `useLanguage` / `translateString` / `useI18nRoot` / `startI18nObserver`）+ 词表 `src/i18n.en.ts` / `src/i18n.missing.ts`（精确匹配 → 动态数量/状态正则 → 短语兜底）；翻译范围由 `data-fdc-i18n` 根节点标记，MutationObserver 跟踪动态节点，用户数据/路径等用 `data-fdc-i18n-skip` 保留原文；toast 的 title/body 也走 `translateString`。

**仍未做**：Python 侧返回给前端的中文消息未统一改成“错误码 + 参数”，只能靠前端正则/短语兜底（动态错误仍可能是中文）；`defaults/tianyi_library_ui/` 旧 Vue 页面不在翻译范围；浏览器端的语言切换/动态翻译仍靠 DEVELOPMENT §6.14.1 手工验证（离线词表与接线契约测试见 `tests/test_i18n_coverage.py`）。

**为什么 / 代价**：英文用户可用、文案集中；剩余工作量主要在 Python 错误消息错误码化与双端持续同步，短期不做也不影响前端双语。

**验收标准（完成情况）**：

- ✅ 至少 `zh-CN` / `en-US` 两套文案；语言可切换并持久化（localStorage），首次打开弹选择；
- ✅（前端）QAM/设置/原生库/详情的用户可见文案走词表或兜底翻译；旧 Vue 库除外；
- ⚠️ Python 关键错误未提供稳定 `reason` 错误码，前端只能兜底翻译；
- ⚠️ 无 CEF/浏览器端自动化测试，语言切换/动态翻译仍靠 DEVELOPMENT §6.14.1 手工验证（离线词表/接线契约见 `tests/test_i18n_coverage.py`）。

**涉及文件**：`src/i18n.ts`、`src/i18n.en.ts`、`src/i18n.missing.ts`、`src/index.tsx`、`defaults/tianyi_library_ui/`、`py_modules/tianyi_service.py`、`docs/DEVELOPMENT.md`。

---

## 9. v0.6 对齐候选（9.2 / 9.4 已落地；9.3 自动重启 Steam 已在 v0.49.0 落地；9.6 已在 v0.3.0 完成；9.8 的 10 平台模拟器已在 v0.6.0~v0.11.0 完成；9.9 百度 OpenAPI 已在 v0.14.0 完成；其余未做）

作者 v0.6 发行版（本地只读参考 `0.6/freedeck-plugin`，不随本仓库分发）在下载管线、模拟器与资源池上完整得多。三轮补全只采纳了下载/Steam 写入相关的少数能力（见 [ARCHITECTURE.md](ARCHITECTURE.md) §13）；**v0.1.1 落地 9.2（compatdata 清理）与 9.4（`7z t` best-effort 校验）；v0.2.0 起步 9.6；v0.3.0 完成 9.6（全量目录 7084 条 / 11 平台 + cover_index 3470 行 + 平台/分类双筛选 UI）；v0.3.1 做数据质量（分类清洗 + validate_catalog --strict CI）**，其余按 **性价比 + 工作量** 从高到低排列，供后续认领。

| # | 候选 | 优先级 | 工作量 | v0.6 出处 | 一句话收益 |
|---|---|---|---|---|---|
| 9.1 | ~~Range 续传探测~~ ✅ | ~~P1~~ | ~~小~~ | `_remote_supports_resume()` | **v0.28.15 已落地**：恢复/换链前探测 Range；不支持则隔离半成品重下 |
| 9.2 | ~~compatdata 卸载清理~~ ✅ | ~~P1~~ | ~~小~~ | `uninstall_installed_game(delete_compatdata=)` | **已在 v0.1.1 落地**：卸载可选回收 Proton 前缀 |
| 9.3 | ~~自动重启 Steam~~ ✅ | ~~P1~~ | ~~小~~ | `main.py::restart_steam` | **v0.49.0 已落地**：可选开关（默认关闭），安装成功且写入快捷方式后自动重启 Steam |
| 9.4 | ~~`7z t` 全量归档校验~~ ✅ | ~~P1~~ | ~~中~~ | `archive_validator.test_archive` | **已在 v0.1.1 落地（best-effort）**：解压前发现坏包并自动重下 |
| 9.5 | SQLite 任务库 | P2 | 大 | `archive_task_db.py` | 任务持久化/查询与崩溃恢复更可靠 |
| 9.6 | ~~平台目录 + 封面索引~~ ✅ | ~~P2~~ | ~~大~~ | `gba_catalog.py` 等 + `generate_*_cover_urls.py` | **v0.3.0 完成**（7084 条/11 平台 + cover_index + 双筛选），**v0.3.1 数据清洗/体检**；封面生成流水线仍未做 |
| 9.7 | 资源池只读 | P2 | 中 | 腾讯文档 smartsheet 读取 | 扩充资源，但不引入投稿/点赞 |
| 9.8 | ~~单平台模拟器闭环~~ ✅（10 平台，全部在线下载 + BIOS/固件部署） | ~~P2~~ | ~~大~~ | `emulator_adapters.py` | **v0.6.0 GBA、v0.7.0 PSP/NDS、v0.9.0 PS1/FC/MD、v0.10.0 全部在线下载、v0.11.0 3DS（Azahar）/PS2（PCSX2）/PS3（RPCS3）/Switch（Eden）、v0.12.0 BIOS/固件部署 + portable 配置（含压缩包、RPCS3 `--installfw`）**；3DS/PS2/PS3 官方包仅 x86_64（aarch64 自动隐藏）；PS1/PS2 BIOS、3DS/PS3/Switch 系统文件由用户自备 |
| 9.9 | ~~百度网盘~~ ✅（v0.17.0 扫码/Cookie 主链路；v0.14.0 OpenAPI 可选回退） | ~~P3~~ | ~~大~~ | `baidu_qr.py` / `baidu_openapi_client.py` | **v0.17.0**：Passport 二维码 → Cookie，QAM 扫码/退出，安装优先 Cookie，任务带百度 Cookie/Referer/UA；**v0.14.0**：OpenAPI（自建应用 OAuth/转存/dlink）作为无 Cookie 回退；**不接 CDP/网页逆向**；仓库提交/目录支持百度（`server=b`） |

### 9.1 ~~Range 续传探测~~（✅ v0.28.15 已落地）

**落地实现（v0.28.15）**：

- `tianyi_client.probe_resume_support(direct_url, headers)` 对直链发 `Range: bytes=0-0`，只看响应头：206 / `Content-Range` / `Accept-Ranges: bytes` 为支持；200 且无 Range 头为不支持；网络异常、非法 URL、其它状态一律保守按支持处理，避免误判导致重下；
- `_readd_task_download()` 仅在存在半成品文件或 `progress > 0` 时探测一次：支持 → 继续 `changeUri` 保留进度（失败再回退 addUri）；不支持 → 日志 `resume unsupported`、`_quarantine_download_file(..., "noresume")` 隔离半成品并从 0 重新下载；
- 正常下载路径不增加探测请求；`tests/test_resume_probe.py` 覆盖 206 / 200+Accept-Ranges / 200+Content-Range / 200 无头 / 异常 5 种探测结果、header 合并，以及换链/重下两条恢复路径；
- DEVELOPMENT 故障排查已补：日志 `resume unsupported` 表示该线路不支持续传。

**仍未做**：探测结果不持久化（每条恢复路径重新探测一次）；aria2 内部的 Range 重试行为不做改写。

### 9.2 ~~compatdata 卸载清理~~（✅ 已在 v0.1.1 落地）

**落地实现（v0.1.1）**：

- `steam_shortcuts.find_compatdata_dirs(app_id)` 跨所有 Steam 库定位 `<library>/steamapps/compatdata/<appid>`；
- `tianyi_service.preview_uninstall()` + `preview_tianyi_uninstall` RPC 返回安装目录与 Proton 前缀占用；QAM 卸载确认框显示两者大小，三按钮：取消 / 仅删游戏文件 / 连 Proton 前缀一起删（默认不删）；
- `uninstall_installed_game(delete_compatdata=...)` 返回 `compatdata: {requested, app_id, paths, removed_paths, freed_bytes}`；
- 路径安全：`_can_remove_compatdata_dir()` 只允许标准 `steamapps/compatdata/<appid>` 结构、拒绝符号链接，appid 由 `_resolve_record_app_id()` 从记录或快捷方式解析。

**仍未做**：`shadercache` / `compatdata` 以外的 per-appid 残留不做自动清理；默认不删的语义保持不变。

### 9.3 ~~自动重启 Steam~~（✅ v0.49.0，默认关闭的可选开关）

**v0.6 参考**：`main.py::_restart_steam_best_effort()`，通过用户会话 `systemctl --user restart steam-launcher.service`（必要时 `sudo -u <user>`）。

**落地实现（v0.49.0）**：

- 设置新增 `auto_restart_steam`（默认关闭；QAM 设置 → 安装行为开关，说明“仅在写入 Steam 快捷方式后触发，可能中断正在运行的游戏”），HTTP / panel state / `state.json` 全链路同步；
- 安装成功且写入 Steam 快捷方式（AppID > 0）后，`install_post_flow._schedule_auto_steam_restart()` 延迟 3 秒 best-effort 调用 `_restart_steam_best_effort()`；同一时间只挂一个重启任务，后台失败只记日志、不影响安装结果；
- 手动路径保留（v0.26.11 起）：安装完成后面板 `steam_restart.pending=true`，QAM 主页显示「Steam 快捷方式已写入」提示，按钮「免重启刷新 / 现在重启 / 稍后」；RPC `restart_steam` / `clear_steam_restart_pending`；
- 重启命令：`systemctl --user restart steam-launcher.service`，显式设置 `XDG_RUNTIME_DIR` / `DBUS_SESSION_BUS_ADDRESS`；仅当插件以 root 运行且目标用户不同才尝试 `runuser` / `sudo -u` 降权（不改变插件运行方式），失败返回错误并提示手动重启；
- 单测：`tests/test_auto_restart.py`（5 个用例）覆盖默认关闭、开启后触发/跳过、best-effort 失败不影响安装。

**边界 / 仍未做**：不检测是否有游戏正在运行（靠默认关闭 + 开关说明规避），也不是默认自动重启；真机 systemd 会话行为需在 SteamOS 验证。

**涉及文件**：`main.py`、`py_modules/install_post_flow.py`、`py_modules/tianyi_service.py`、`py_modules/tianyi_store.py`、`py_modules/tianyi_http.py`、`src/index.tsx`、`tests/test_auto_restart.py`。

### 9.4 ~~`7z t` 全量归档校验~~（✅ 已在 v0.1.1 落地，best-effort）

**落地实现（v0.1.1）**：

- `SevenZipManager.test_archive()` 在解压前对主卷执行 `7z t`（默认超时 900 s）；**7z 缺失或无法执行时返回"跳过校验"，不阻断安装**（后续解压仍需要可用 7z）；
- 校验失败 → `_schedule_archive_repair()`：隔离坏包（`*.freedeckcy-archive-invalid-*`）+ 原直链自动重下一次（每任务一次，`post_processed` 不置真）；重下完成后自动重新安装；
- 第二次仍失败 → 任务 `failed`，用任务行「重试」按钮人工重试；
- 单测覆盖：校验成功 / 失败 / 7z 不可执行跳过 / 自动重下与二次失败路径。

**仍未做**：没有 hash/签名校验；超时与"按体积跳过校验"暂未做成可配置项（当前固定 900 s 超时、始终尝试）；`7z t` 会多读一遍大包，属已知开销。

### 9.5 SQLite 任务库（P2，工作量：大）

**v0.6 参考**：`archive_task_db.py`（SQLite + WAL + 资源/文件任务表）。

**为什么**：`state.json` 全量重写、并发写要靠内存锁；任务多/崩溃时容易丢最后状态。SQLite 可做原子更新、历史查询与恢复。

**代价**：要设计 schema、迁移现有 `state.json`、保留兼容读取；引入数据库文件权限/备份/清理策略；测试量明显增加。

**验收标准**：

- 新库 `~/.local/share/freedeckCY/tianyi/tasks.db`（0700 目录 / 0600 文件），WAL 模式；
- 首次启动自动从 `state.json` 迁移任务与已安装记录，失败回退 JSON；
- 任务状态更新为行级 UPSERT，不再整文件重写；崩溃后重启能恢复到最近一致状态；
- 单测覆盖迁移、并发更新、损坏库回退；README/DEVELOPMENT 说明两个文件的职责。

**涉及文件**：`py_modules/tianyi_store.py`（或新增 `task_store.py`）、`py_modules/tianyi_service.py`、`tests/`、`docs/`。

### 9.6 ~~平台目录 + 封面索引~~（✅ 已在 v0.3.0 完成，v0.3.1 数据清洗）

**落地实现（v0.3.0 / v0.3.1）**：

- **全量目录**：`defaults/tianyi_catalog/freedeckcy_catalog.csv`（16 列，**7084 条有效 / 11 平台**：PC 2540 / FC 1475 / NDS 722 / PSP 575 / GBA 553 / 3DS 305 / PS2 250 / PS1 194 / PS3 194 / MD 191 / Switch 85）；旧 `gamebox_all_links_*.csv` 保留为回退；
- **可复现**：`scripts/merge_v06_catalog.py` 从上游 v0.6 目录（7041 行 / 28 列）合并生成，补 43 条旧目录独有条目；
- **封面索引**：`defaults/tianyi_catalog/cover_index.csv`（3470 行，来自 v0.6），按 `game_id`/标题补齐、不覆盖已有值；合并后 **6823 / 7084 条资源自带封面**；
- **封面缓存**：`cover_cache.json`（0600，正缓存 7 天 / 负缓存 30 分钟），优先级"目录静态 → 缓存 → Steam 商店 → ProtonDB"；
- **平台/分类双筛选 UI**：库页两行筛选条（全部平台 + 各平台；全部分类 + Top12 分类），手柄焦点顺序 搜索框→搜索按钮→平台条→分类条→卡片；
- **链接格式**：`_is_valid_tianyi_url()` / `parse_share_url()` 支持 `/t/<code>` 与 `/web/share?code=` 两种天翼分享链接；
- **数据质量（v0.3.1）**：`normalize_categories()` 加载时清洗分类（去平台名/去重/模拟器兜底），数据 606 行改写、「模拟器」606 条；`scripts/validate_catalog.py --strict` 进 CI，重复 `game_id`/非法链接/空标题/分类混平台名会让 CI 红；
- 测试：`make test` 353 用例（含 `tests/test_catalog_platform.py` / `tests/test_droiddeck.py` / `tests/test_emulator.py` / `tests/test_cloud_auto.py` / `tests/test_submissions.py` / `tests/test_baidu_integration.py` / `tests/test_emulator_saves.py` / `tests/test_storage_options.py` / `tests/test_diagnostics.py` 与分类清洗/默认目录洁净度用例）。

**仍未做**：封面索引的**生成流水线**（`generate_*_cover_urls.py` 类脚本；当前 index 直接来自 v0.6）、无网络时纯离线封面库；模拟器 10 平台已全部接入（见 9.8）。

### 9.7 资源池只读（P2，工作量：中，**合规风险高**）

**v0.6 参考**：腾讯文档 smartsheet 资源池（`get_qqdocs_login_url` / `_decode_qqdocs_smartsheet_blob` / `list_resource_pool_catalog`）。

**为什么**：资源池能补充失效清单；只读模式比"投稿/点赞"风险低。

**代价**：依赖腾讯文档登录态与私有解析；内容来源不可控、合规风险仍高；需要缓存与筛选（防止恶意链接）。

**验收标准**：

- 只读：仅拉取/解析资源池目录（需要腾讯文档登录态，或支持手工导出表格导入），**不实现投稿、点赞与 CDP 自动操作**（不采纳项见 §10.2）；
- 默认关闭、显式开启；解析结果先落到本地缓存文件，人工可审查；不自动混入主清单；
- 校验 `down_url` 域名/重复项；单测用固定 fixture，不联网；
- 文档显著标注版权/合规风险。

**涉及文件**：`py_modules/tianyi_service.py`、`py_modules/game_catalog.py`、`defaults/`、`tests/`、`docs/`。

### 9.8 ~~单平台模拟器闭环~~（✅ 10 平台已完成，全部在线下载；v0.12.0 BIOS/固件部署完成）

**落地实现（v0.6.0 起 / v0.7.0 注册表 / v0.9.0 六平台 / v0.10.0 全部在线下载 / v0.11.0 十平台）**：

- `py_modules/emulator_manager.py` 的 `EmulatorSpec` 注册表当前接入 **10 个平台**：
  - GBA = mGBA 0.10.5（x64/arm64，首次安装在线下载）；
  - PSP = PPSSPP 1.20.4、NDS = melonDS 1.1、PS1 = DuckStation（需 BIOS）、FC/MD = Mesen2 2.1.1（共享缓存）；
  - **3DS = Azahar 2126.2（仅 x86_64，需 system files）**；
  - **PS2 = PCSX2 v2.8.2（仅 x86_64，需 BIOS）**；
  - **PS3 = RPCS3 build-8d6b42e（仅 x86_64，需固件）**；
  - **Switch = Eden v0.2.1（x86_64 + aarch64，需 prod.keys + 固件）**；
- **架构能力矩阵**：`available_platforms(arch)` 按 `spec.assets` 过滤——x86_64 可用全部 10 个；aarch64（DroidDeck）只有 GBA/PSP/NDS/PS1/FC/MD/Switch，3DS/PS2/PS3 **没有 arm64 官方包**，目录查询用白名单过滤后条目与平台筛选条都不出现（`emulator_status` 返回"已隐藏该平台"）；
- 解析顺序（无内置包分支）：`FREEDECKCY_<PLATFORM>_BIN` → 已下载/已解包（`emulators/<state_key>/<arch>/`）→ 系统命令 → Flatpak（mGBA 的 `io.mgba.mGBA`；3DS 用 `org.azahar_emu.Azahar`，SteamOS 自动安装）；`emulator_status` 可按需返回 `source=download`，安装时 `ensure_emulator` 下载并按 AppImage/zip 分别解包（不依赖 FUSE）；
- BIOS/固件部署（v0.12.0）：`emulator_setup.setup_emulator()` 扫描 `bios/<platform>/`（含 `.zip/.7z/.rar`，7zz 解压到 `_extracted/` 缓存），部署到各模拟器目录并写 portable 配置（PS1 `<AppDir>/bios`+DuckStation INI、PS2 三处 BIOS+PCSX2 INI、NDS bios/firmware、Switch keys/`.nca`、PS3 `--installfw`、3DS sysdata、GBA/PSP 全屏配置）；只补缺失/只改单个键，部署消息并入安装完成消息；
- **v0.10.0 打包变化**：`scripts/fetch_emulator.sh` 与 `make emulator-runtime` 删除、`defaults/runtime/mgba/` 不再打包，插件包不集成模拟器（约 68MB→45MB）；离线可手动预置缓存或用 `FREEDECKCY_*_BIN`；
- **v0.14.1 3DS SteamOS 修复**：Azahar 官方 AppImage 在 SteamOS 有上游 #127/#953 兼容问题，SteamOS 3.9.5 上优先 Flathub Flatpak `org.azahar_emu.Azahar`（`_is_steamos`/`flatpak_installed`/`_ensure_flatpak`，自动 `remote-add` + `install`，失败重试 system 安装后回退 AppImage）；3DS wrapper 强制 XWayland（`QT_QPA_PLATFORM=xcb`/`SDL_VIDEODRIVER=x11`）；已安装 3DS 记录由后台 `_repair_emulator_launchers` 自动重写启动脚本，无需重装；system files 增 Flatpak 数据目录；测试 330；
- 测试 `tests/test_emulator.py` / `tests/test_catalog_platform.py`（架构白名单、目录计数、3DS Flatpak/wrapper、PS1 m3u）；`make test` 353 用例。

**剩余 / 边界**：3DS Flatpak 真机验证（SteamOS 3.9.5/Deck）、无 Flatpak 环境的 AppImage 兼容增强（如自带 runtime/依赖）、模拟器真机验证（DroidDeck/ARM64）、模拟器存档恢复/冲突映射（上传已在 v0.15.0 完成）、多碟游戏（`.m3u`/多 `.cue`）与 BIOS/固件版本校验；BIOS/固件/keys 由用户自备（版权原因，插件只部署不下载）；3DS/PS2/PS3 的 arm64 官方包不存在，ARM 设备无法安装；所有已接平台**不含存档管理**。

**涉及文件**：`py_modules/emulator_manager.py`、`py_modules/game_catalog.py`（`allowed_platforms` 白名单）、`py_modules/tianyi_service.py`、`defaults/tianyi_library_ui/`、`tests/test_emulator.py`、`tests/test_catalog_platform.py`、`docs/`。

### 9.9 ~~百度网盘~~（✅ v0.17.0 扫码/Cookie 主链路；OpenAPI 可选回退）

**已完成**：

- **v0.17.0 主链路（扫码/Cookie）**：Passport `getqrcode` → `unicast` 长轮询（waiting/scanned/confirmed）→ `qrbdusslogin` 换 `BDUSS/STOKEN/PTOKEN`（v0.18.0 补 BAIDUID CookieJar、HTTP 状态/错误诊断，轮询非超时网络错误转 `stage=failed`）；QAM「百度网盘（扫码登录）」二维码/取消/退出；Cookie 存 `state.json` 的 `baidu_login`（0600），扫码 session 仅内存 180s；安装计划**优先 Cookie**，任务 aria2 带百度 Cookie/Referer/UA，重试按 provider 重取直链；
- **v0.14.0 OpenAPI（可选回退）**：自建应用 OAuth oob + token 自动刷新、公开分享转存 `/FreedeckTmp`、dlink 下载、安装后清理；**没有 Cookie 时**才走这条链路；
- 仓库提交/目录支持百度链接（`server=b`）；测试 348 用例。

**明确不做**：

- CDP/网页接口逆向（Cookie 只从百度 Passport 官方扫码接口拿）；
- 公共应用/内置 App Key（OpenAPI 需自建应用）；
- 绕过百度限速、转存配额/风控的“加速”能力。

**剩余（未做）**：

- **扫码确认/换 Cookie 的真机验证**（目前只实测 `getqrcode` 返回 PNG、`unicast` 未扫码返回 waiting）；
- Cookie 自动续期/失效检测与提醒、多账号切换；
- 百度网页接口变更的兼容层（扫码/直链接口可能变动）；
- OpenAPI 转存失败/配额满的分级重试与提示。

---

## 10. 明确不建议做

### 10.1 移植 release 的百度网盘 / 模拟器整合 / 资源池

- **理由 1（合规）**：这些功能会进一步扩大盗版资源的分发面（新增网盘源、模拟器 ROM 分区、用户上传资源池），版权与云盘服务条款风险显著高于现状。
- **理由 2（来源）**：百度网盘与模拟器已在本仓库独立实现；只剩上游的**资源池/专有实现**仅存在于其发布包，没有可维护源码基线，逆向/重写成本高且无法跟随上游修复。
- **理由 3（工程）**：本仓库的补全目标是"让现有能力可维护、可构建、可测试"，新增资源分发渠道与该目标冲突，会稀释有限维护精力。
- **结论**：不移植、不内置、不提供接入指引；如确需扩展，应先解决版权合规问题，并作为独立项目维护。

### 10.2 不采纳 v0.6 的具体方案

- **`plugin.json` 的 `flags: ["root"]` + `steam_host_writer` + `sudo -u deck` 写 Steam 文件**：v0.6 让插件以 root 运行，再用 helper 降权写文件。本插件始终以 deck 用户运行，引入 root 会扩大权限面、增加 Decky 审核/误用风险；当前"同用户原子写 + 写前备份 + 写后回读"已够用（见 ARCHITECTURE §13.3）。
- **腾讯文档资源池的点赞 / 投稿**：需要腾讯文档登录态 + CDP 投稿（`_submit_resource_pool_entry_via_cdp` 等），属于用户生成内容/运营功能，显著扩大合规面；只读版本作为 §9.7 候选保留。**投稿需求改走 v0.13.0 的仓库 Issue/PR 通道（§9.10）**，不碰腾讯文档登录态。
- **百度网页版 CDP 采集 / 未公开接口**：需逆向网页接口/采集登录态，维护成本与封号风险高；v0.17.0 改为**百度 Passport 官方扫码**拿 BDUSS/Cookie（主链路），OpenAPI 仅可选回退，**仍不做 CDP/网页接口逆向**。
- **为了"对齐 v0.6"而退回"仅主库"**：v0.6 不解析 `libraryfolders.vdf`、`compatdata` 只在主库找；本仓库已支持多库/SD 卡/Flatpak，**明确不回退**。

### 10.3 其他不做项

- 不做任何绕过云盘限速/风控的"加速"能力（现状已是"不设上限"，不额外优化）；
- 不收集用户数据、不上报使用统计；
- 不内置资源搜索/推荐等运营功能（只读随包 CSV 或 §9.7 的只读资源池缓存）。

---

## 其他小项（P3 候选）

| 事项 | 说明 | 验收要点 |
|---|---|---|
| Decky 原生游戏库 ✅ | **v0.20.0 起，v0.27.20 视觉/输入重构，v0.37.0 原生任务中心**：QAM `LibraryPage`（modal 优先/route 兜底）；封面网格、Hero、分类货架、骨架屏、详情页、30 条/页+加载更多、安装源选择与已安装动作；全部走 callable。**剩余**：扫描多目录 | 已完成；旧网页库仅调试/回退 |
| 原生任务进度页 ✅ | **v0.37.0 已落地，v0.37.1 增强**：原生游戏库「任务」页签分「进行中 / 失败 / 最近完成」三组，展示阶段/进度/速度/安装状态；单任务暂停/继续/重试/移除，批量全部暂停/继续/重试；callable `get_tianyi_task_center`（recent_limit 1–100），仅任务页签打开时 1.5s 轮询（页面隐藏时跳过），v0.37.1 增加已下载/总大小、剩余时间、分卷角标、换源重试、诊断与最近任务移除。**边界**：复用既有任务与暂停/重试接口，不新增下载调度；移除只删任务记录不删已下载文件；最近完成默认 20 条 | 已完成；QAM 主页任务进度保留 |
| 游戏库视觉/手柄/触控 ✅ | **v0.27.0–v0.27.20 已落地**：响应式封面网格/卡片、Hero/分类货架、海报详情页、骨架屏、焦点动效；搜索/筛选/更新按钮对齐；隐藏分类白条；顶栏单行；焦点环/顶部安全区；D-pad/左摇杆、A/B、L1/R1、L2/R2、触控板滚动 | 已完成；以真机 CEF 尺寸验证 |
| SD 卡/外置存储选择 ✅ | **v0.19.0 已落地**：`storage_options.py` 解析 `/proc/mounts`，识别 `/run/media`（SteamOS SD）、`/media`、`/mnt`、`/storage`（DroidDeck）、`/sdcard` 可写子挂载（过滤系统 fstype/挂载根），返回 free/total；QAM「路径」页一键切换下载/安装目录，建议 `freedeckCY/{downloads,installed}`。**剩余**：自定义子目录名、容量不足预警、Steam 库同盘检测 | 已完成；后续按"剩余"继续 |
| 库页时长隔离 ✅ | **v0.25.0 已落地**：`LibraryTimeBlock` 只在 `data.managed===true` 时渲染，未匹配/未加载直接 `return null`（不显示"加载中"）；`get_library_game_time_stats()` 先 `_resolve_installed_record_by_app_id()` 按 AppID 精确匹配、再按标题归一化，未匹配返回 `managed=false`+全 0 且不调用 `resolve_hltb_stats`；只影响插件安装/补录游戏。**剩余**：可选手动开关（如"库页显示时长"设置） | 已完成 |
| 原生库返回/关闭修复 ✅ | **v0.24.0 起，v0.27.12+ 根节点 onCancel**：modal 用 `onClose→modal.Close()`，route 用 `Navigation.NavigateBack()`；顶部栏返回/Steam 库/刷新；「Steam 库」走 `Router.NavigateToLibraryTab()`；B 键绑定详情/库根节点。**剩余**：全屏模式优化 | 已完成 |
| 原生库兜底 + QR 超时 ✅ | **v0.23.0 起，v0.26.51 移除版本标识**：QAM「游戏库」`showModal(<LibraryPage />)` 优先、`Navigation.Navigate(LIBRARY_ROUTE)` 兜底；百度扫码点击立即 toast，前后端超时与 `Baidu QR` 日志（只记 sign 长度）。**剩余**：前端热重载提示 | 已完成；版本以插件列表/package.json 为准 |
| 诊断自检 + 一键诊断包 ✅ | **v0.22.0 已落地**：QAM 设置「诊断」页「运行自检」（`run_tianyi_diagnostics`，summary + 每项 label/status/detail/fix）与「导出诊断包」（`export_tianyi_diagnostics_file`，写下载目录 0600 zip）；检查插件/目录/runtime/目录数据/Steam/存储/天翼网络/百度 QR/任务/日志；zip 含 `diagnostics.json`/`self-check.json`/`log-tail.txt`/`README.txt`；百度 QR 只输出 sign 长度。**剩余**：日志在线查看、诊断上传（如 issue 附件自动上传） | 已完成；网络项受连通性影响 |
| 扫描已安装 + 自动补 Steam ✅ | **v0.21.0 已落地**：扫描入口移到 **QAM 设置 → 安装**（原生库已安装页不再有按钮）；`scan_installed_games()` 用 `list_all_shortcuts_sync()` 同名/同 exe 查重，PC 用 `_find_scanned_executable()` 找 exe、模拟器 `ensure_emulator(allow_download=False)` + wrapper 自动补建快捷方式；第二遍补已有 `steam_app_id=0` 的 PC；返回 `steam_added`/`steam_recovered_count`/`shortcut_error`。**剩余**：自定义 exe 选择（Steam 自动重启已由 §9.3 v0.49.0 可选落地） | 已完成；Steam 需重启/切用户/重开库页才显示新快捷方式 |
| 扫描已安装游戏 ✅ | **v0.18.0 已落地**：`scan_installed_games()` 扫 `settings.install_dir` 一层（最多 500 项，跳过 compatdata/steamapps/downloads 等），按目录名与目录标题归一化匹配，回填 Steam appid、模拟器用 `find_rom_file()` 找 ROM，补 `TianyiInstalledGame`；网页库「扫描已安装」按钮 + `POST /api/tianyi/installed/scan`。**边界**：只扫一层、目录名需匹配、只补记录不建快捷方式 | 已完成；后续按需支持自定义目录名别名 |
| 自动云存档（Ludusavi + gamewatch + 模拟器存档）✅ | **v0.8.0 已落地**：内置 Ludusavi 清单（53,549 游戏，MIT）做标题/SteamID 匹配并解析到 Proton 前缀，与原有 Proton 扫描合并；gamewatch 每 8 s 检测游戏退出，只上传**刚退出的那个 game_id**（30 s 防抖）；指纹（相对路径+size+mtime，≤5000 文件）持久化去重，未变化 `reason=unchanged`；设置 `cloud_save_auto_upload` 默认开、QAM 可关。**v0.15.0 模拟器存档上传**：`emulator_saves.py` 覆盖 10 平台（GBA/FC/MD/NDS 单游戏按 ROM 匹配；PSP/PS1/PS2/3DS/PS3/Switch 共享记忆卡/标题目录按路径签名去重），`source_strategy=emulator_saves`；设置 `cloud_save_include_emulators` 默认开。**v0.16.0 恢复/拆分**：`restore_roots`/`build_restore_targets` 白名单恢复（同机原父目录/跨机首根、冲突确认、`*.freedeckcy-bak-*` 备份）；PSP/PS3（PARAM.SFO）、3DS（NCSD title id）按游戏拆分；PS1 多碟 `.m3u` 优先/自动生成。**剩余**：PS1/PS2 单片记忆卡、Switch 目录仍不能按游戏拆；跨设备 3DS 路径可能退化到根目录；共享卡冲突策略（整卡覆盖）仍较粗；3DS/Switch 大目录裁剪、跨设备同步/版本保留 | 已完成上传+恢复/拆分；后续按"剩余"继续 |
| 第一梯队：目录浏览 / 分页 / 排序 / 已安装管理 / 诊断导出 / 更新检查 ✅ | **v0.5.0 已落地，v0.27.20 改为原生 30 条/页+加载更多/筛选 chip**：库页打开即浏览全部资源、平台/分类/排序筛选、已安装页签、诊断导出、更新检查 | 已完成 |
| DroidDeck 适配 ✅ | **v0.4.0 已落地**：ARM64 运行时选择（`make runtime ARCH=aarch64`）、`is_droiddeck()` 检测、ARM Proton 自动解析（`droiddeck-proton-arm64`/`11-arm64`）、双 Steam 根（x64 客户端优先）、`PACKAGE_ARCH` 打包（`-arm64`/`-universal`）。**尚未真机验证**；模拟器在 aarch64 可用 GBA/PSP/NDS/PS1/FC/MD/Switch（v0.11.0），3DS/PS2/PS3 因无 arm64 官方包被目录白名单自动隐藏（§9.8） | 真机验证通过后回归本项；详见 [DROIDDECK.md](DROIDDECK.md) |
| 目录数据体检 / 分类清洗 ✅ | **v0.3.1 已完成**：`normalize_categories` + `normalize_catalog_categories.py` 清洗 606 行，`validate_catalog.py --strict` 进 CI（封面覆盖 96.3%，总大小约 39 TB） | 已完成，后续仅在数据变更时复用 `make normalize-catalog` / `make validate-catalog` |
| 日志路径可配置 ✅ | **v0.37.0 已落地**：`FREEDECKCY_LOG_FILE` 覆盖日志路径（`~` 展开、仅绝对路径且父目录已存在，不自动建目录），非法/不可用值回退默认 `/tmp/freedeckcy.log`（Windows 无 `/tmp` 时回退系统临时目录）；`scripts/doctor.sh` / `make doctor` 同步使用并显示实际路径。**边界**：需在插件启动前设置；日志仍 0600 + O_NOFOLLOW、5MB×3 轮转 | 已完成 |
| 下载完整性升级为 hash | 目前只比对 `file_size` | 清单提供 sha256 时校验；不提供时保持现状 |
| `7z t` 之外的归档增强 | §9.4 落地后，再评估非标准分卷命名识别 | 归档预检错误码统一、可读 |
| `make doctor` 自检 | 用一条命令检查运行时/Steam 路径/state 权限 | 与诊断页共享同一套检测函数，CI 不跑（依赖真实环境） |
| 云上传真机冒烟 CLI ✅ | **v0.48.0 已落地**：`python3 scripts/cloud_smoke.py` 提供 check / list / upload / download 四个动作（`make cloud-smoke`），支持 `--cookie-file`/`FREEDECKCY_COOKIE`、`--impl auto/python/node` 与 `--json`；只向用户自己的天翼账号上传指定测试文件，输出脱敏、不打印 cookie/token，仅手动运行不进 CI | 需真实天翼账号；用法见 [CLOUD_SMOKE.md](CLOUD_SMOKE.md) |

---

| 双语界面/首次语言选择 ✅ | **v0.28.14 已落地**：首次打开 QAM 插件显示中文/English 选择；localStorage 持久化；QAM/设置/原生库/详情通过 `data-fdc-i18n` 根节点和 MutationObserver 翻译，支持动态数量/状态；QAM 主页可切换 | 已完成；剩余：后端动态错误消息仍可能为中文、i18n 无自动化测试 |
| 我的：收藏/最近/隐藏 ✅ | **v0.28.19 已落地**：`library_prefs.py` 本机偏好（0700/0600 原子写）；详情页收藏/隐藏；「我的」Tab 三货架；主目录排除隐藏项；最近按启动/安装时间排序 | 已完成 |
| 批量安装 ✅ | **v0.28.19 已落地**：目录页批量选择最多 20 个，`batch_install_games()` 顺序创建安装任务，单个失败不中断，返回成功/失败汇总 | 已完成 |
| Mod Profile 导出/导入 ✅ | **v0.36.0 已落地**：JSON 导出/检查/匹配计划/确认应用；脱敏、版本不匹配不自动应用 | 已完成 |
| 从链接安装 Mod ✅ | **v0.36.0 已落地**：Thunderstore 页面/版本/下载链接、https 直链 zip、来源记录、依赖告警；不做站内搜索 | 已完成 |
| 加载器生命周期 ✅ | **v0.36.0 已落地**：卸载/删除加载器、备份恢复、原生 Mod 启停、打开原生目录 | 已完成 |
| Mod 管理器完整生命周期 ✅ | **v0.36.0 已落地**：zip/tar/7z/rar、加载器检测/本地安装、元数据/依赖/顺序、游戏更新检测、打开目录、完整 UI | 已完成 |
| 本地 Mod 管理器（P0） ✅ | **v0.36.0 已落地**：本地 zip/目录导入、安装/卸载、启停、优先级/冲突、备份恢复原版、Mod Profile；不接远程源 | 已完成 |
| 本地导入 / Save Vault / 备份迁移 / 环境健康 / 统计 / 评分 ✅ | **v0.36.0 已落地**：设置「工具」页、详情存档快照、本地导入、备份计划、环境检查、周/月统计、共享配置评分；Web 1.22.0 评分/热门/发现/管理备份 | 已完成 |
| Web 公共配置发现页 / API ✅ | **Web 1.22.0 已落地/已部署**：公开页新增「配置发现」区块（导航 `#discover`，进入视口或 hash 直达时懒加载），跨游戏浏览**审核通过**的启动配置；平台 chip 过滤（PC/PSP/GBA…Switch 共 11 个平台 + 全部）、最新/热门排序、12 条/页翻页，目录标题按 `/api/catalog/search` 补全并缓存 localStorage。详情弹窗复用 `GET /api/profiles/{id}`，支持匿名评分（1–5 星）/下载计数/举报/复制或导出只读配置摘要（应用配置仍在插件端）。新增公开接口 `GET /api/profiles/discover?game_id=&platform=&sort=&page=&limit=`（`sort` 取 `latest`/`popular`；默认 20、上限 50；仅 `approved`；公开摘要字段不含 `device_id`/审核信息/启动参数；`Cache-Control: no-store`；非法参数 400）；新增索引 `idx_shared_profiles_status_updated`、`idx_shared_profiles_status_platform_updated`；既有按游戏列表/详情/评分接口保持不变 | 已完成 |
| 启动配置社区分享 ✅ | **v0.36.0 已落地**：匿名分享（env 默认不分享）、Web 先审后发、插件按游戏浏览/预览/应用/举报、危险 env 双重过滤 | 已完成 |
| 游戏启动配置中心 ✅ | **v0.36.0 已落地**：per-game 启动参数、Proton 工具、模拟器参数、环境变量、备注；PC 快捷方式 + per-game Proton，模拟器 wrapper，未安装安装后自动应用 | 已完成；详情页入口 |
| Web 管理备份 / 审计日志 / 存储概览 ✅ | **Web 1.22.0 已部署**：管理员 `GET /api/<admin-path>/backup` 下载含 DB/目录/更新清单/升级历史 + `manifest.json`（size/sha256）的 zip，每日自动备份保留最近 7 份（`data/backups/auto/auto-backup-YYYYMMDD.zip`，`AUTO_BACKUP_RETENTION` 可调），升级备份保留最近 5 份；`POST /api/<admin-path>/backup/verify` 只读校验上传的备份 zip（manifest/白名单/路径穿越/大小与 sha256/DB 与目录缺失/版本差异，不写数据目录）；后台「系统 / 关于」页含存储概览（数据目录/SQLite/目录/更新资产大小、两类备份数量与体积、磁盘 total/used/free）与审计日志（`admin_audit_log`，按 username/method/status/q 筛选、CSV 导出最多 10000 条、保留 180 天、不含请求体/密码） | 已完成 |
| 社区治理 / 评论点赞举报/离线队列 ✅ | **v0.36.0 已落地**：Web 1.7.0 评论点赞/最热/举报/封禁/管理面板；插件昵称、排序、评论点赞/举报、封禁只读、离线 pending 队列 | 已完成 |
| 共享评论/点赞 ✅（插件侧） | **v0.28.19 已落地**：插件远端优先、失败回退本机并标「共享/本机/离线」；Web 1.5.0 升级包已生成并随当前 Web 1.22.0 部署，共享模式生效 | 已完成；管理 UI 未做 |
| 详情页评论/点赞/点踩 ✅ | **v0.28.18 已落地**：每个游戏详情页有「玩家评价」区，点赞/点踩单选可取消、评论列表与发表/删除；数据存本机 `community.json`（0600，200 条/游戏，500 字/条），详情页标注本机存储 | 已完成；共享社区需 web 系统提供 API/审核 |
| 插件内一键更新 ✅ | **v0.28.17 已落地**：`prepare_tianyi_update_install` 返回当前架构更新包 URL/SHA256/版本；设置「诊断 → 安装更新」调用 Decky 原生安装器（`utilities/install_plugin`），Decky 确认后自动下载/校验/覆盖/重载；不可用时回退「下载更新包」手动安装 | 已完成；需真机确认 Decky 安装弹窗 |
| 存储清理中心 ✅ | **v0.28.17 已落地**：`storage_cleanup.py` 扫描更新包、`*.freedeckcy-*` 隔离文件与历史云存档备份；设置「清理」页按类别显示数量/占用，只删除可安全重新获取的类别，历史备份默认保留 | 已完成；后续可增加任务未完成分片/日志空间统计 |
| 体检/校验直接重装 ✅ | **v0.28.17 已落地**：校验发现 `needs_reinstall` 时主按钮「重新下载」；健康中心中间按钮「重新下载（N）」调用 `reinstall_tianyi_installed_games()` 按原安装目录批量建任务（最多 20 个，单个失败不中断） | 已完成 |
| 已安装游戏更新检测 / 一键更新 ✅ | **本版已落地**：`TianyiInstalledGame` 新增 `catalog_signature`（目录条目的稳定指纹：`game_id/title/down_url/pwd/platform/size_bytes/openpath/server/steam_appid` 的排序 JSON sha256，封面等展示字段变化不误报）；安装收尾 `_finalize_group_install` 与「扫描已安装」写入基线，旧 `state.json` 记录首次 `check_tianyi_installed_updates` **只补基线、不报更新**。已安装页签加载时静默检查，卡片显示「可更新」徽章与「更新」按钮，顶栏「检查更新 / 全部更新」；更新语义复用 `reinstall_installed_game`，即**重新下载并覆盖安装（等同重装，不是差量补丁）**，任务进入原生任务中心，确认弹窗明示旧文件会被替换、本地/云存档不删除、更新前先退出游戏。callable `check_tianyi_installed_updates` / `update_tianyi_installed_game`；HTTP `GET /api/tianyi/installed/updates` / `POST /api/tianyi/installed/update`；已安装视图新增 `update_available` / `catalog_title` / `latest_size_bytes`。**边界**：只比对本地目录快照（不联网解析分享、无逐文件哈希与版本号），目录刷新依赖既有「检查并更新游戏列表」/手动导入；目录里没有条目或记录无基线时不报更新；「全部更新」逐个串行、单个失败不中断；不做定时/后台自动检查 | 已完成；后续可做差量更新与定时检查 |
| 下载管理：失败任务批量重试 ✅ | **v0.28.16 已落地**：callable `retry_all_tianyi_tasks` 按列表顺序重试全部 `status=error` / `install_status=failed|gave_up` 任务（最多 50 个），单任务异常不中断；QAM 下载列表新增「全部重试」，完成后汇总成功/失败并刷新面板。活动/已完成任务不参与 | 已完成；后续可按失败阶段筛选重试 |
| 安装可靠性：校验/修复、体检、诊断/换源、环境自检 ✅ | **v0.28.14 已落地**：`verify_installed_game` 检查目录/主程序或 ROM/启动脚本/Steam 快捷方式并区分可修复与需重下；`repair_installed_game` 重建快捷方式、Proton 映射与四件套美术；`installed_health_report` 全量体检并可一键修复可修复项；`diagnose_task` 输出阶段/原因/建议，`retry_task_with_fallback` 与 `retry_task` 自动换源（只切一次）；`preflight_install` 检查目录可写与 512MB 空间下限，设置「环境」页可手动检查，安装确认弹窗异常时提示「仍然下载」。`tests/test_install_reliability.py` 20 个用例 | 已完成；后续可按需做「一键修复全部」与健康报告导出 |

## 参考

- 架构与问题清单：[ARCHITECTURE.md](ARCHITECTURE.md)
- 与作者 v0.6 的能力对照：[ARCHITECTURE.md](ARCHITECTURE.md) §13
- 本地开发、调试、故障排查：[DEVELOPMENT.md](DEVELOPMENT.md)
- 当前测试基线：`make test` → 4754 tests（Linux CI；2026-12 v0.58.28）
