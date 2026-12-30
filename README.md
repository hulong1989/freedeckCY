# FreedeckCY

> [English](README.en.md) | 中文

[![CI](https://github.com/hulong1989/freedeckCY/actions/workflows/ci.yml/badge.svg)](https://github.com/hulong1989/freedeckCY/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/hulong1989/freedeckCY)](https://github.com/hulong1989/freedeckCY/releases)
[![License](https://img.shields.io/github/license/hulong1989/freedeckCY)](LICENSE)

> **关于本项目**：FreedeckCY 是 [Freedeck](https://github.com/panyiwei-home/Freedeck) 的衍生分支（fork），
> 版本号从 **0.1.0** 起步、当前 **0.58.39**，与原仓库的 0.2–0.3 版本号不连续；上游作者已停止维护。
> 与上游的差异（已对齐 / 我们更强 / 不采纳）见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) §13。
>
> 交流群：见仓库 Issues / Discussions

FreedeckCY 是面向 **Steam Deck 与 Windows** 的游戏库下载客户端：以社区维护的游戏目录为入口，把「浏览目录 → 从天翼 / 百度 / 夸克 / 迅雷网盘下载 → 解压安装 → 进 Steam 库」做成客户端里的几步操作，并整合模拟器、BIOS/固件、存档与云存档、游戏更新、社区评价和自动更新。

本仓库是 **Decky Loader 插件端**；Windows 客户端与 Web 目录/云存档服务由同一套协议配套提供。

> **品牌说明（v0.58.27）**：用户可见名称统一为 **FreedeckCY**；仓库名/URL、环境变量、数据目录、云存档根、UA、路由、zip 顶层目录与发布包名等技术标识仍为 `freedeckCY`。插件目录仍为 `freedeckCY/`，`plugin.json` 的 `name` 为 `FreedeckCY`；从 ≤v0.58.26 升级见 [CHANGELOG.md](CHANGELOG.md) v0.58.27。

## 最新平台兼容（v0.58.39）

- **Windows 0.12.43 已发布（2026-12-30）**：修复百度扫码确认后停在「已扫码，请确认」并过期——helper 连续轮询、20s 长轮询、`status=1+v` 确认、poll Cookie 共享、pan Referer；helper `003aae84…` 已重建。portable 124,362,982 B / Setup 91,032,808 B，GitHub Release `win-v0.12.43`。
- **Windows 0.12.42 已发布（2026-12-28）**：同步无 `xml.etree` 环境二维码修复——helper 去掉模块级 SVG 导入，夸克/迅雷 PNG 优先、SVG 失败不阻断；helper `fb1c230f…` 已重建。portable 124,361,750 B / Setup 91,046,112 B，GitHub Release `win-v0.12.42`。
- **Windows 0.12.41 已发布（2026-12-28）**：修复 0.12.40 真机登录回归——百度二维码内容错误（改用真实 `qr_content`/PNG）、百度/夸克扫码后验活/自动 health 误杀、百度 405 限流冷却、夸克/迅雷 PNG 兜底；helper `87c3fc8a…` 已重建。portable 124,359,645 B / Setup 91,110,880 B，GitHub Release `win-v0.12.41`。
- **Windows 0.12.40 已发布（2026-12-27）**：四种网盘登录彻底修复——天翼官方 PC 新 appId 9317140619 全链路 + ssoLogin 换 Cookie；**新增百度扫码登录**（stokenList 网盘 STOKEN + 验活）；夸克 302/能力校验；迅雷保留真扫验证旧 client + v3 包装；helper 已重建（`645a40a1…`，含 `baidu_qr`）。portable 124,343,909 B / Setup 91,058,920 B，GitHub Release `win-v0.12.40`。
- **Windows 0.12.39 已发布（2026-12-27）**：游戏目录同步随机发现 / 每 15 秒自动换（对齐插件 0.58.33/0.58.34）；配套 Web 1.85.6 的 `/api/catalog/search?sort=discover&seed=`；便携 ZIP 124,274,887 B / Setup 90,984,088 B，GitHub Release `win-v0.12.39`。
- **Windows 0.12.38 已发布（2026-12-26）**：云盘扫码/下载全链路修复 + 重建 cloud-helper（`f5302429…`，修天翼扫码递归 P0 等）；便携 ZIP 124,274,313 B / Setup 90,960,432 B，Web 清单 `win-client/latest` = 0.12.38，GitHub Release `win-v0.12.38`；使用新自签证书（SHA1 `3FC74293A70316E1D7A603105D063C89F241A148`），0.12.37+ 自动更新正常。

- **v0.58.39 四种网盘登录修复**：天翼切官方 PC 新 appId 9317140619 全链路（unifyLoginForPC→getUUID→qrcodeLoginState→getSessionForPC→ssoLogin 换 COOKIE_LOGIN_USER）+ QAM 原生扫码；百度补 stokenList 网盘 STOKEN 与登录后验活；夸克 302 Cookie 轮换/能力校验；迅雷保留真扫验证的旧 client + v3 包装并补瞬时错误；四种登录成功后自动健康校验。
- **v0.58.34 游戏库自动换**：默认随机发现页每 15 秒自动轮换（不用点「换一批」），Hero/分类货架/最近更新一起换；搜索/筛选/批量/安装/详情/翻页/下滚/页面隐藏时自动暂停；搜索栏显示「每 15 秒自动换一批」提示。
- **v0.58.33 游戏库随机发现**：默认排序改为「随机发现」，每次打开生成随机 seed 洗牌；新增「换一批」，刷新/清空筛选/重新进入都会换一批；最近更新 shelf 从最多 50 条新增中按同一 seed 轮换 12 条；同一 seed 加载更多不重不漏；显式排序（默认/名称/大小）保持确定性。
- **v0.58.32 网盘扫码登录 + 下载修复**：夸克扫码补 `auth/pc/flush` 与 `__puus`（不再假成功）；百度 `qrbdusslogin` 非严格 JSON 解析修复、bdstoken `/disk/main` 兜底、Cookie/STOKEN 同域与 auth hop；天翼/夸克栏目文件夹分享递归展开（194 条 PS3、Sakura Wars 10 分卷等）；百度 QR 第一次 poll 后二维码消失、天翼桥接页切窗口误杀二维码、Quark/Xunlei 轮询状态机；迅雷 refresh_token / 登录后转存取链；下载换链自动刷新 Cookie/Header、旧包隔离、相对子目录；plan RPC 脱敏；Windows helper 天翼扫码递归 P0 修复（见 Windows CHANGELOG）。
- **v0.58.31 审计遗留修复**：改「备份包路径」立即作废旧恢复计划 / 检查结果 / 错误并禁用执行（需重新生成）；Mod 区所有 loader（列表 / 加载器 / 依赖 / 游戏更新 / 备份 / 原生 Mod / 配置）统一请求序号 + 挂载 + 游戏 + 安装态守卫，切游戏 / 卸载 / 重装 / 卸载组件后的旧响应不再回填；Mod 配置编辑器新增首屏顶部「关闭」与 Escape 兜底，其它市场 / 配置弹窗统一 `useFdcModalEscape`（ownerDocument + 输入框守卫 + 叠加栈 + cleanup + 忙碌保护）；Steam 工坊本地超时 / 兜底 / 状态文案英文模式补翻译，后端动态中文错误保持原样；同步 Web 1.85.2新增的 `missing_pwd` 健康状态（「缺少提取码」，红色风险源，自动选源会跳过）。
- **v0.58.30 审计修复**：英文备份恢复确认框不再中英混排；Steam 工坊结果行显示 Mod 标题；修复搜索/清 Key 的旧请求竞态；底部手柄提示（Esc 关闭等）英文模式正确翻译。
- **Steam 工坊弹窗关闭修复（v0.58.30）**：`SteamWorkshopModal` 根 Focusable 补 `onCancel`（B/返回可关）；header 行末尾增加始终首屏可见的「关闭」按钮；window `keydown` Escape 兜底（输入框内不拦截）；其它独立市场 / 配置弹窗根 Focusable 也补 `onCancel`。
- **真机修复（v0.58.28）**：详情页 eyebrow 移除 `text-transform: uppercase`，「FreedeckCY 游戏库」恢复品牌大小写；`translateString()` 增加语言门控，中文模式确认弹窗不再中英混排（英文模式不变）；未安装游戏不再请求 Mod 列表 / 配置文件、不显示红色读取失败，只显示友好提示。
- **品牌显示名（v0.58.27）**：用户可见文案统一为 `FreedeckCY`；`plugin.json` 的 `name`、前端 `manifest.name`、`definePlugin` 返回的 `name` 与自更新 `utilities/install_plugin` 参数同步改为 `FreedeckCY`，`plugin_directory` 与设置/数据目录仍为 `freedeckCY`（不受影响）。**从 ≤v0.58.26 升级**：旧版内置自动更新仍以旧 name 调用 Decky 安装器，若更新中断请重启 Decky Loader，或用「开发者 → 从文件安装插件」重装 v0.58.27 zip 后重启一次；v0.58.27 起自更新使用新 name。
- **SteamOS 3.9.8 + Decky Loader 4.0.0**：前端依赖升级 `@decky/ui 5.0.4` / `@decky/api 1.2.0`，适配新版 Steam ESModule 客户端；loader API 仍连接 v2，同时兼容 Decky 3.3.1 与 4.0.0。已对 18 个 `DFL.*` 导出/嵌套成员做静态审计，并为 `staticClasses` / `gamepadTabbedPageClasses` 缺失或空映射增加安全降级；未在真实 Deck 上实机验证。
- **Python 3.14**：Decky 4.0.0 自带 Python 3.14.8；本轮在 Python 3.12.14 上为 **4789 passed / 10 skipped**（上一版 v0.58.30 在 3.14.11 与 3.12.14 上同为 4768 passed / 10 skipped；本轮环境未装 3.14，未复跑），CI 已加 3.12 + 3.14 矩阵。
- **Decky 插件商店**：已完成元数据/许可证/布局/检查脚本等工程适配，但**尚未提交、未通过审核**；当前存在内容合规、AI/LLM 条款、Store 构建缺运行时等硬阻断，详见 [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md)。不要在没有人工确认前提交 PR。

## 软件简介

- **双端游戏库**：Steam Deck Decky 插件 + Windows 桌面客户端，共用社区目录与云存档账号。
- **四网盘下载**：天翼云盘、百度网盘、夸克网盘、迅雷网盘；支持分享解析、转存/直链、多源切换。
- **游戏安装**：aria2 多连接下载、7zz 解压、自动 Steam 快捷方式、Proton 兼容映射、分卷包处理。
- **模拟器与固件**：10 个平台（FC/GBA/MD/NDS/3DS/PS1/PS2/PSP/PS3/Switch）、BIOS/固件部署、首次启动配置。
- **存档与社区**：Save Vault 快照、游戏级云存档、跨端同步、评分评论、共享启动配置。
- **维护能力**：目录签名校验、游戏更新检测、客户端/插件自动更新、诊断与备份。

> Web 系统：https://your-freedeckcy-server.example（目录、提交审核、账号、云存档、社区、封面与更新分发）
> 当前版本：插件 **0.58.39** / Windows **0.12.43** / Web **1.85.6**

> ⚠️ **免责声明**
> 本项目从互联网收集游戏资源分享链接，属于**盗版资源分发**，违反云盘服务条款，也涉及版权风险。仓库中的工程补全只做依赖、打包、缺陷修复、文档与测试，**不建议也不认可**在实际设备上部署使用。请支持正版。

---

## 截图

| QAM 插件主页 | 原生游戏库 | 游戏详情 |
|:---:|:---:|:---:|
| <img src="docs/images/qam-home-en.png" width="280" alt="QAM 插件主页"> | <img src="docs/images/game-library-en.png" width="280" alt="原生游戏库"> | <img src="docs/images/game-detail-en.png" width="280" alt="游戏详情"> |
| 中英双语切换、Game Library / Settings 入口 | 搜索、筛选、分类货架与已安装页签 | 详情、下载源选择与安装操作 |

## 当前状态

| | 说明 |
|---|---|
| 当前版本 | **0.58.39**（见 [CHANGELOG.md](CHANGELOG.md) / [English](CHANGELOG.en.md)） |
| 代码基线 | 从上游 Freedeck 2026-02 的早期版本（0.2）fork；上游已停止维护 |
| 测试 | **4789 tests（Linux CI）**，覆盖目录、安装、云存档、百度、模拟器、存储、更新等离线逻辑 |
| CI | Python 测试 / UI 构建 / 前端 hooks 作用域检查 / x86_64 与 aarch64 运行时冒烟 |
| 数据目录 | `~/.local/share/freedeckCY/`（`state.json` 权限 0600，目录 0700） |
| 游戏库数据 | **CSV 不再随仓库同步**；客户端/插件首次从 Web 目录拉取（线上约 1.2 万条，持续更新） |
| Web 系统 | 独立项目，不在本仓库、不进入插件包；当前 **Web 1.85.6**（公开游戏目录、四网盘来源、账号与云存档、社区评论、封面代理、插件/Windows 更新分发）；插件只通过 `catalog_url` 拉取并验签服务器 CSV |

### 文档索引

| 文档 | 内容 |
|---|---|
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | 实现结构、原生游戏库/输入模型、协议、数据与边界 |
| [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) | 本地开发、真机 CEF 调试、测试、故障排查、提交清单 |
| [docs/DROIDDECK.md](docs/DROIDDECK.md) | Android/ARM64 安装、功能支持、输入与排障 |
| [docs/ROADMAP.md](docs/ROADMAP.md) | 后续方向与已落地状态 |
| [docs/WINDOWS_CLIENT.md](docs/WINDOWS_CLIENT.md) | Windows 客户端说明、功能、架构与数据目录 |
| [docs/WEB_SYSTEM.md](docs/WEB_SYSTEM.md) | Web 系统说明、目录/账号/云存档/更新分发与部署 |
| [docs/UPSTREAM_SERVER.md](docs/UPSTREAM_SERVER.md) | 上游服务器依赖分析（FreedeckCY 不依赖） |
| [CHANGELOG.md](CHANGELOG.md) | 逐版本变更记录 |

## 核心功能

### 游戏库与下载

- **Decky 原生游戏库**：插件内浏览、搜索、平台/分类筛选、排序、分页、加载更多、已安装页、**我的**（收藏/最近/隐藏）与**批量安装**，不依赖网页。
- **游戏库三阶段视觉改版**：响应式封面网格、Hero 推荐区、卡片来源/已安装角标、折叠筛选工具栏、分类货架、海报式详情页、已安装卡片、骨架屏与焦点动效。
- **双语界面**：首次打开选择中文 / English，选择结果本地保存；QAM 主页和设置页都可随时切换，立即生效；QAM、设置、游戏库、详情、常用动态状态和检查更新弹窗走英文翻译层；Steam 自身/后端动态消息可能仍为中文。
- **Steam Deck 原生输入**：D-pad/左摇杆焦点导航、A 选择、B 关闭详情/游戏库、L1/R1 切页、L2/R2 约 0.8 屏滚动；触控板/触摸纵向列表与横向货架滚动；焦点卡片自动滚入可视区，焦点环/顶部安全区完整可见。
- **详情页评论**：每个游戏详情页可点赞/点踩、发表/删除评论、评论点赞、举报，支持「最新/最热」排序；Web 1.7.0 可用时共享评论（昵称、封禁、管理员治理），否则回退本机并自动排队，恢复后补发。
- **启动配置中心**：每个游戏可保存启动参数、Proton 工具、模拟器额外参数、环境变量与备注；PC 写入 Steam 快捷方式 LaunchOptions + per-game Proton 映射，模拟器重写启动脚本；未安装游戏安装后自动应用。
- **配置分享**：可把本机启动配置（环境变量默认不分享）提交到社区，管理员先审后发；其他用户可按游戏浏览、预览、一键应用，并举报不合适配置。
- **本地导入 / Save Vault / 备份迁移**：扫描本地游戏并导入、存档快照与只读恢复计划、状态备份包与迁移计划。
- **环境健康 / 游玩统计 / 配置评分**：模拟器环境检查、周/月游玩统计、共享配置评分与兼容标签。
- **链接健康**：游戏详情下载源显示链接健康标签，自动优先选择健康源。
- **本地 Mod 管理器**：游戏详情导入本地 zip/tar/7z/rar/文件夹，安装/卸载/启用/禁用、优先级冲突、备份恢复原版、每游戏 Mod Profile 导出/导入；加载器检测/安装/卸载/备份恢复、原生 Mod 启停、元数据/依赖/加载顺序、游戏更新检测、Mod 配置文件编辑与打开时自动检查更新；支持从 Thunderstore/GameBanana/Nexus 下载直链 URL 安装（不做站内搜索）。
- **四网盘资源**：
  - 天翼、百度、夸克、迅雷来源均可直接入目录。
  - 同一游戏存在多个网盘来源时自动合并，详情页让用户选择。
  - 卡片显示来源：`大小 · 天翼云盘 / 百度网盘 / 夸克网盘 / 迅雷网盘`。
- **下载安装链路**：aria2 多连接下载（默认 16 分片）→ 7zz 解压 → 自动写 Steam 快捷方式、Proton 兼容映射与封面。
- **分卷/多包**：识别 `.7z.001` / `.part1.rar` / `.z01+zip` 等常见分卷，全部下完才安装，只解主卷、只注册一次 Steam。
- **目录 CSV 手动导入（v0.57.0）**：校验、备份旧清单、原子替换；QAM 设置 → 路径可直接导入本地 CSV。
- **安装后自动重启 Steam（可选，v0.57.0）**：默认关闭；开启后写入快捷方式即自动重启 Steam，新游戏立即出现在库中。
- **断点与恢复**：aria2 运行时元数据落盘；插件重载附着老进程，会话丢失时按文件路径认领 + 原直链换链续传；恢复前探测 Range，不支持续传的线路会隔离半成品并从 0 重下。
- **完整性保护**：按资源清单大小比对落盘结果；异常先隔离并自愈重下。解压前 `7z t` 校验（best-effort），损坏包自动重下一次。
- **解压保护**：等待 `.aria2` 释放、大小稳定后再解压；空文件/HTML 错误页提前拦截。
- **Steam 配置安全**：`shortcuts.vdf` / `config.vdf` 写前留时间戳备份（保留 12 份），无变化不重写。
- **下载管理**：全部暂停/继续、全局限速、失败任务单个/全部重试；任务进度在插件主页展示。
- **原生任务中心**：原生游戏库新增「任务」页签，分「进行中 / 失败 / 最近完成」三组展示阶段、进度与速度；单任务暂停/继续/重试/移除（移除不删已下载文件），批量全部暂停/继续/重试；仅任务页签打开时每 1.5s 轮询。
- **任务中心增强（v0.37.1）**：进行中行显示已下载/总大小、剩余时间与分卷角标；失败任务支持「换源重试」与「诊断」（阶段/原因/建议）；最近任务可直接移除；页面隐藏时跳过轮询。
- **安装可靠性**：
  - **安装前环境自检**：检查下载/安装目录可写性与剩余空间，设置页「环境」页可手动检查；安装确认弹窗发现异常时提示「仍然下载」。
  - **已安装校验/修复**：逐项检查安装目录、主程序/ROM、Steam 快捷方式；可一键重建快捷方式、Proton 映射与四件套封面，文件缺失时明确提示需重下。
  - **全量体检**：库页顶栏汇总正常/异常/需重下，列出异常游戏；可一键修复可修复项，或对需重下的游戏直接「重新下载」。
  - **失败诊断/换源**：失败任务可查看阶段、原因与建议；在同一游戏的天翼/百度源间换源重试，当前源重试失败时也会自动换源一次。
- **存储位置**：
  - 下载目录支持「内置硬盘 / SD 卡 / 外置存储」一键切换。
  - 内置硬盘固定 `~/Downloads`；外置使用 `<SD>/freedeckCY/downloads`，并显示剩余空间。
  - 安装目录同样支持「内置硬盘 / SD 卡 / 外置存储」切换；内置安装目录固定 `~/Games/freedeckCY`。
- **可选启动文件**：目录 `executable_name` 指定 PC 主 exe / ROM；留空自动识别。
- **免重启刷新**：安装后尝试 SteamClient Refresh，失败则提示重启 Steam。

### 百度网盘

- **扫码登录百度网盘**：Passport `getqrcode → unicast → qrbdusslogin`，保存 `BDUSS/STOKEN/PTOKEN` 及扫码会话 Cookie。
- **登录健康检查**：设置页检查 BDUSS、STOKEN、账号信息、bdstoken、`/FreedeckTmp` 转存目录。
- **分享解析**：`share/verify` 取 `BDCLND` → 打开 `/s/1...` 页面 → `share/list` 100 条/页分页。
- **转存下载**：创建 `/FreedeckTmp` → `share/transfer`（`ondup=overwrite`）→ `filemetas` → dlink 302，安装后清理临时文件。
- **OpenAPI 可选回退**：没有扫码 Cookie 时可配置百度开放平台应用；主链路仍是网页 Cookie。
- **Cookie 存储**：`state.json` 的 `baidu_login`，文件权限 0600；退出登录会清除。

### 目录与更新

- **服务器 CSV 目录**：设置页「检查并更新游戏列表」用 ETag / Last-Modified + SHA256 判断，有变化才下载，提示新增数量。
- **Ed25519 签名**：目录 CSV 与更新清单都验签；验签失败保留旧目录。
- **内置目录服务器**：
  - 默认地址编码内置，设置页不显示真实地址。
  - 设置页留空 → 使用内置服务器。
  - 手动填写 URL → 覆盖内置地址；清空并保存 → 恢复内置。
  - 启动时自动检查目录更新。
- **自有服务器插件更新**：
  - 优先请求目录服务器（Web 1.3.0+）：
    ```text
    GET /api/update/latest
    GET /api/update/latest.json.sig
    GET /api/update/asset/<file>.zip
    ```
  - 版本清单 Ed25519 验签，更新包 SHA256 校验。
  - 服务器不可用时回退 GitHub Release。
  - 手动点「检查更新」强制绕过缓存；自动缓存 2 分钟。
  - 更新包固定保存到内置硬盘 `~/Downloads`，不再跟随 SD 卡下载目录。
- **插件内更新**：设置「诊断 → 插件更新」检查；「安装更新」直接调用 Decky 原生安装器，确认后自动下载/校验/覆盖/重载；也可只下载更新包手动安装。
- **诊断与自检**：检查插件版本、目录、运行时、Steam、SD 卡、网络、百度扫码、任务与日志；一键导出脱敏 zip。
- **存储清理**：设置「清理」页扫描更新包、隔离的坏文件/半成品与历史云存档备份，按类别显示占用；只清理可安全重新获取的文件。

### 云存档、模拟器与时长

- **自动云存档**：Ludusavi 清单（53k+ 游戏）+ gamewatch 进程检测；游戏退出后只上传该游戏，未变化自动跳过。
- **云存档恢复**：冲突探测、覆盖前就地备份；支持 PC Proton 与模拟器存档恢复。
- **模拟器 10 平台**：GBA（mGBA）/ PSP（PPSSPP）/ NDS（melonDS）/ PS1（DuckStation）/ FC、MD（Mesen2）/ 3DS（Azahar）/ PS2（PCSX2）/ PS3（RPCS3）/ Switch（Eden）。
  - 首次安装在线下载官方包，插件包不集成模拟器。
  - 3DS/PS2/PS3 仅 x86_64；aarch64 自动隐藏。
  - BIOS/固件部署：PS1/PS2 BIOS、PS3 固件、3DS system files、Switch keys 由用户自备。
- **PS1 多碟**：多 `.cue/.chd` 自动生成 `freedeckcy-multidisc.m3u`。
- **游玩时长**：监听 Steam 启动/退出事件累计；只在 FreedeckCY 管理的游戏详情页展示。

### 工程与安全

- **前端 hooks 作用域检查**：`scripts/check-ui-scope.mjs` 检查 `useMemo/useCallback/useEffect` 依赖数组中的未定义标识符，CI 与 `make check-ui` 执行，防止设置页 `ReferenceError` 再次进包。
- **更新流程拆分**：`py_modules/update_flow.py` 的 `UpdateFlowMixin` 负责服务器/GitHub 更新检查与下载，`TianyiService` 只做编排。
- **P0 拆分阶段 1B（v0.38.0）**：Mods 域 91 方法 / 2,732 行拆成 `mods_flow.py` / `mod_install_flow.py` / `mod_profile_flow.py` 三个 mixin，并新增 `service_common.py`；主文件 17,130 → 14,340 行，公共 RPC/HTTP 契约不变。剩余 diagnostics/storage、install/cloud-save/login/panel/covers 分阶段继续拆。
- **P0 拆分阶段 1D（v0.39.0）**：Community 域 20 方法 / 442 行拆成 `community_flow.py` 的 `CommunityFlowMixin`，`COMMUNITY_BANNED_MESSAGE` 随迁并由主文件 re-export；主文件 14,340 → 13,866 行，公共 RPC/HTTP 契约不变。
- **P0 拆分阶段 1C（v0.40.0）**：Diagnostics + Storage 域 16 方法 / 617 行拆成 `diagnostics_flow.py` 的 `DiagnosticsFlowMixin`；`_redact_text` / `_tail_text` / `_task_to_view` 等 5 个 helper 下沉 `service_common.py`；主文件 13,866 → 13,226 行。
- **P0 拆分阶段 2A（v0.41.0）**：安装 / 卸载域 53 方法 / 2,038 行拆成 `install_flow.py` 与 `install_post_flow.py` 两个 mixin；`service_common.py` 补齐异常/分享 URL/尺寸/脱敏等 helper；主文件 13,226 → 11,103 行。
- **P0 拆分阶段 2B（v0.42.0）**：云存档域 55 方法 / 2,726 行拆成 `cloud_save_flow.py` / `cloud_save_restore_flow.py` / `cloud_path_flow.py` 三个 mixin；主文件 11,103 → 8,347 行。
- **P0 拆分阶段 3A（v0.43.0）**：登录采集域 29 方法 / 1,096 行拆成 `login_capture_flow.py` 的 `LoginCaptureFlowMixin`；`LocalWebNotReadyError` 下沉 `service_common.py`；主文件 8,347 → 7,232 行。
- **P0 拆分阶段 3B/3C/3D（v0.44.0）**：登录、目录/封面、面板 72 方法 / 2,099 行拆成 `login_flow.py` / `catalog_flow.py` / `cover_flow.py` / `panel_flow.py`；主文件 7,232 → 5,027 行；修复后台安装调度测试竞态。
- **P0 拆分阶段 4A/4B/4C（v0.45.0）**：任务/已安装/时长/库偏好 55 方法 / 1,892 行拆成 `tasks_flow.py` / `installed_flow.py` / `playtime_flow.py` / `library_flow.py`；主文件 5,027 → 3,123 行。
- **P0 收尾阶段 4D/4E/4F（v0.46.0）**：本地导入/共享配置/Save Vault 60 方法 / 2,256 行拆成 `local_import_flow.py` / `profiles_flow.py` / `save_vault_flow.py`；主文件 3,123 → **1,004 行**，P0 目标 <1,500 达成。
- **P0 全部完成**：17,130 → 1,004 行，全部业务域 mixin 化。
- **P1.4 完成（v0.48.0）**：纯 Python 云上传/分享解析成为默认路径（`cloud_crypto.py` / `tianyi_cloud_upload.py` / `tianyi_share_resolver.py`）；**默认 Release 不再包含 Node**，包体约 10.9MB；`FREEDECKCY_CLOUD_IMPL=auto|python|node` 仍可切换，本地 `make runtime` 默认仍带 Node 便于回退。
- **本地 HTTP 服务**：仅监听 `127.0.0.1:59271`，校验 Host/Origin，请求体有上限。
- **Cookie/Token 脱敏**：日志、诊断包、错误信息对 BDUSS/STOKEN/cookie 做脱敏。
- **依赖内置 CA**：`py_modules/cacert.pem` 优先于系统 CA，规避 Decky Python CA 不完整导致的证书错误。
- **日志路径可配置**：`FREEDECKCY_LOG_FILE` 覆盖默认 `/tmp/freedeckcy.log`，支持 `~` 展开、仅接受绝对路径且父目录已存在（不自动建目录），非法/不可用值回退默认；日志仍 0600 + O_NOFOLLOW、5MB×3 轮转；`make doctor` 使用同一变量并显示实际路径。
- **CI**：pytest、ruff/mypy 静态检查、UI 构建、hooks 作用域检查、x86_64/aarch64 运行时冒烟、目录数据校验、打包冒烟；tag 推送自动发布 GitHub Release。

## 环境要求

- SteamOS 或其他 Linux（x86_64 / aarch64）
- [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader)
- 天翼云盘账号；百度网盘功能需要百度账号扫码
- 插件自行拉起的外部依赖：`aria2c`、`7zz`；默认 Release **不含 node**，云操作走纯 Python；本地/回退构建仍可用 `make runtime` 带 Node

## 安装

### 方式 A：Release 包（推荐）

Releases 提供带运行时二进制的安装包（默认无 Node）：

| 包 | 适用设备 |
|---|---|
| `freedeckCY-v0.58.1.zip` | Steam Deck / x86_64 Linux |
| `freedeckCY-v0.58.1-arm64.zip` | DroidDeck / Android ARM64 |

下载后使用 **Decky → 开发者 → 从文件安装插件**，选择对应 zip，重启 Decky Loader。
校验值见 Release 中的 `.sha256` 文件。

### 方式 B：源码打包

```bash
git clone <this-repo> freedeckCY && cd freedeckCY
make runtime              # 下载 aria2c / 7zz / node 到 defaults/runtime/
make runtime RUNTIME_ONLY=aria2,7z   # 不下载 node（纯 Python 云实现）
make package              # 产出 dist-artifacts/freedeckCY-v0.58.1.zip
```

### 方式 C：DroidDeck / ARM64

```bash
make runtime ARCH=aarch64
make package-droiddeck    # 产出 dist-artifacts/freedeckCY-v<version>-arm64.zip
```

在 DroidDeck 的 Decky 菜单里 **Import plugin zip**。路径、Proton、Android 存储细节见 [docs/DROIDDECK.md](docs/DROIDDECK.md)。

## 首次使用

1. 安装插件并重启 Decky Loader。
2. Decky 快捷菜单 → FreedeckCY → 设置：
   - 路径 → 下载目录：选择「内置硬盘」或 SD 卡。
   - 路径 → 安装目录：选择内置或外置。
   - 游戏目录：默认使用内置服务器，无需填写。
3. 账号 → 扫码登录天翼云盘 / 百度网盘（按需）。
4. 游戏库 → 选择游戏 → 选择下载源（双网盘时）→ 安装。
5. 设置 → 诊断 → 运行自检 / 导出诊断包。

## 从源码开发

### Python 侧

改 `py_modules/` 后重载 Decky 插件即可，无需构建。

### React 插件面板

```bash
pnpm install
pnpm build          # 产出 dist/index.js
pnpm check:ui       # hooks 依赖作用域检查
```

### 测试与检查

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q          # 或 make test，当前 4789 个用例
make check-ui                # 前端 hooks 作用域检查
make doctor                  # 环境诊断（只读）
make package-droiddeck       # ARM64 包
```

CI 同时执行目录数据校验、提交校验、打包冒烟与 x86_64/aarch64 运行时冒烟。

更多细节：

- [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) — 架构、时序、接口、问题清单
- [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md) — 开发、调试、排障
- [docs/DROIDDECK.md](docs/DROIDDECK.md) — Android / ARM64
- [docs/ROADMAP.md](docs/ROADMAP.md) — 后续计划
- [docs/UPSTREAM_SERVER.md](docs/UPSTREAM_SERVER.md) — 上游服务器依赖的逆向记录

## 常用环境变量

| 变量 | 作用 |
|---|---|
| `FREEDECKCY_CATALOG_CSV_URL` | 覆盖内置目录服务器地址（无头/自动化部署用） |
| `FREEDECKCY_GAME_CATALOG_CSV` | 覆盖资源清单 CSV 路径 |
| `FREEDECKCY_COVER_INDEX_CSV` | 覆盖封面索引 CSV 路径 |
| `FREEDECKCY_CATALOG_JSON` | 改读 NewFreedeck 兼容 JSON（本地路径或 `https://`，默认关闭） |
| `FREEDECKCY_ARIA2_BIN` | 指定 aria2c 路径 |
| `FREEDECKCY_7Z_BIN` | 指定 7zz 路径 |
| `FREEDECKCY_ALLOW_CATALOG_HTTP` | `1` 时启用目录导入/回滚 HTTP 端点（默认关闭，原生设置走 RPC） |
| `FREEDECKCY_CLOUD_IMPL` | `auto`（默认，Python 优先）/ `python`（禁用 Node）/ `node`（旧实现） |
| `FREEDECKCY_NODE_BIN` | 指定 node 路径（仅回退时使用） |
| `FREEDECKCY_PROTON_TOOL` | 覆盖 Proton 兼容工具名；`none` 表示不写映射 |
| `FREEDECKCY_STEAM_ROOT` | 覆盖 Steam 根目录（Flatpak / 自定义安装） |
| `FREEDECKCY_STATE_FILE` | `clear_freedeckcy_tasks.sh` 使用的 state.json 路径 |
| `FREEDECKCY_LOG_FILE` | 覆盖日志文件路径（默认 `/tmp/freedeckcy.log`；需绝对路径且父目录已存在，非法/不可用值回退默认；需插件启动前设置） |
| `FREEDECKCY_PORT` | `make doctor` 检测的本地服务端口（默认 59271） |
| `FREEDECKCY_TLS_CA_FILE` | 覆盖 TLS CA 文件（默认优先内置 `cacert.pem`） |
| `FREEDECKCY_LUDUSAVI_MANIFEST` | 覆盖 Ludusavi 存档清单路径 |
| `FREEDECKCY_BAIDU_OPENAPI_APP_KEY` | 百度开放平台 App Key（可选回退） |
| `FREEDECKCY_BAIDU_OPENAPI_SECRET_KEY` | 百度开放平台 Secret Key（可选回退） |
| `FREEDECKCY_BAIDU_OPENAPI_REFRESH_TOKEN` | 百度 refresh_token（无头环境） |

模拟器路径变量（`FREEDECKCY_MGBA_BIN`、`FREEDECKCY_PPSSPP_BIN` 等）见 [docs/DEVELOPMENT.md](docs/DEVELOPMENT.md)。

## 工作原理（一屏版）

```text
目录：内置/自定义 CSV（Ed25519 验签）
        │
        ▼
解析分享（天翼 / 百度 Cookie）→ 直链 + Cookie
        │
        ▼
aria2c 多连接下载 ──▶ 7zz 解压 ──▶ Steam 快捷方式/Proton/封面
        │
        ▼
Steam 库出现游戏（尝试免重启刷新，失败再重启 Steam）

插件更新：自有服务器 /api/update/latest（签名清单）
        │
        ▼
下载包到 ~/Downloads → SHA256 → Decky 从文件安装
```

云存档走另一条：`Proton 前缀存档目录 → 7z + manifest.json → 云盘 freedeckCYCloudSaves/`，恢复时反向操作并做冲突确认。

## 目录速览

```text
main.py                     Decky 插件入口（RPC 薄转发 + 后台维护循环）
py_modules/
  tianyi_service.py         业务编排：安装/云存档/登录/时长/诊断
  update_flow.py            插件更新检查与下载（UpdateFlowMixin）
  tianyi_client.py          天翼云盘协议、TLS、直链、上传
  baidu_client.py           百度网页协议：verify/列表/转存/直链/清理/健康检查
  baidu_qr.py               百度 Passport 扫码登录（BDUSS/STOKEN/PTOKEN）
  catalog_signature.py      目录/更新清单的 Ed25519 验签
  game_catalog.py           目录解析、平台/分类、provider 合并、封面索引
  storage_options.py        内置硬盘 / SD / 外置存储检测
  tianyi_http.py            本地 HTTP 路由
  tianyi_store.py           state.json 数据模型与读写
  server_manager.py         aiohttp 生命周期、Host/Origin 校验
  aria2_manager.py          aria2 运行时复用、JSON-RPC、续传
  seven_zip_manager.py      7zz 解压/压缩、`7z t` 校验
  emulator_manager.py       模拟器注册表与在线下载（10 平台）
  emulator_setup.py         BIOS/固件部署、portable 配置
  save_manifest.py          Ludusavi 存档匹配
  gamewatch.py              游戏进程检测（自动云存档）
  steam_shortcuts.py        Steam 快捷方式/Proton/封面/备份
  archive_bundle.py         多分卷识别
  cacert.pem                内置 CA bundle
src/index.tsx               Decky 面板（构建产物 dist/）
scripts/check-ui-scope.mjs  前端 hooks 作用域检查
defaults/tianyi_catalog     运行时目录缓存（CSV 不入库，首次从 Web 拉取）
defaults/ludusavi           存档清单（53,549 游戏）
submissions/                仓库游戏提交 JSON / schema
py_modules/node_fallback/*.js                Node 回退脚本（分享解析兜底、云存档上传；默认走纯 Python）
scripts/                    运行时获取/打包/诊断/目录校验/提交合并
docs/                       架构/开发/路线图/DroidDeck
tests/                      pytest 用例（4789 个）
CHANGELOG.md                版本变更
Makefile                    runtime / package / package-droiddeck / test / check-ui / doctor / ...
```

## 安全说明

- 本地服务仅监听 `127.0.0.1`，Host 必须是回环地址；写请求校验 Origin，拒绝跨站。
- 不返回 `Access-Control-Allow-Origin: *`。
- `share_url` 仅接受 `cloud.189.cn` / `*.189.cn` / `pan.baidu.com`。
- `state.json` 含登录 Cookie，目录 0700、文件 0600。
- 更新清单 Ed25519 验签，更新包 SHA256 校验。
- 云存档覆盖前就地备份为 `*.freedeckcy-bak-<时间戳>`。

## 独立 Web 提交系统

玩家投稿网页 + 管理员/审核员后台 + SQLite + 服务器 CSV 是**独立项目**，不在本仓库、也不在插件包内。

插件只负责：

- 通过 `catalog_url` 下载目录 CSV；
- 通过自有服务器更新接口检查插件更新；
- 验签与 SHA256 校验。

Web 1.4.0 起，提交表单支持分别填写天翼云盘链接和百度网盘链接；审核通过生成一条或两条目录记录（`server=t` / `server=b`）。

Web 1.82.2 起，后台提供管理员操作审计日志（筛选 + CSV 导出）、数据备份（手动 zip、每日自动备份保留最近 7 份、升级备份保留最近 5 份）、备份只读校验与存储概览；公共页提供配置发现、评分与热门排序。

Web 1.83.0 / 1.84.0 起，后台提供链接健康服务端自动定时检查（管理端「链接健康 → 自动定时检查」，默认停用）与内置链接健康 checker（`link_health_checker/`，升级包自带，不再依赖外置 gamer520）。

## 游戏提交（仓库）

两种方式：

1. **Issue 表单**：网页库「提交游戏」，或直接打开 [Issue 表单](https://github.com/hulong1989/freedeckCY/issues/new?template=submit-game.yml)。维护者加 `auto-merge` 标签后立即合并，另有每 6 小时定时任务。
2. **PR**：复制 `submissions/examples/example-pc.json` 到 `submissions/<平台>-<游戏名>.json`，运行 `python scripts/validate_submissions.py` 后提 PR。

只提交分享链接，不要上传游戏文件；字段与规则见 [submissions/README.md](https://github.com/hulong1989/freedeckCY/blob/main/submissions/README.md)。

## 已知问题

- **下载目录不可写**：设置页保存的目录无写权限时，插件会自动回退到 `~/Downloads`，避免“天翼服务未初始化”。

- **云盘接口不稳定**：天翼私有签名、百度网页接口都可能随官方调整失效。
- **百度登录**：Cookie 失效后需要重新扫码；转存受账号空间/接口配额/安全验证影响；临时文件删除失败不影响已下载文件。
- **云存档真机冒烟**：python3 scripts/cloud_smoke.py / make cloud-smoke，见 [docs/CLOUD_SMOKE.md](docs/CLOUD_SMOKE.md)。
- **云存档**：v0.57.0 起上传/恢复默认走纯 Python，Node 仅作回退（默认 Release 不含 node）；PS1/PS2 记忆卡、Switch 存档目录仍可能无法按游戏拆分。
- **模拟器**：首次安装需联网下载官方包；PS1/PS2 BIOS、PS3 固件、3DS system files、Switch keys 需自备；3DS/PS2/PS3 仅 x86_64。
- **DroidDeck**：ARM64 适配尚未完整真机验证。
- **更新**：需要 Web 1.3.0+ 发布签名清单；服务器不可用时才回退 GitHub。更新包固定写入 `~/Downloads`。
- **目录合并**：仅「同标题 + 同平台 + 不同网盘」才会合并；同网盘重复条目保持独立。
- **工程债务**：`tianyi_service.py` 仍较大，已完成更新流程拆分，安装/云存档/登录流程继续拆分中。
- **i18n 长尾**：已修复动态模板、确认弹窗与中文模式语言门控，但后端返回的中文错误消息/用户数据仍可能保留中文。

完整问题清单与优先级见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) 的「问题清单」。

## 许可

[BSD 3-Clause](LICENSE)（来自 Decky 插件模板，保留原始版权声明）。

第三方运行时与依赖的许可证、来源和 SHA-256 见 [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md)；
Decky Plugin Store 上架兼容性、当前阻断与提交清单见 [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md)。
本项目**尚未提交、也未通过** Decky Plugin Store 审核；提交前必须先完成该文档中的人工确认项（内容合规为硬阻断）。
