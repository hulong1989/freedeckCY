> Windows 客户端源代码不在本仓库；这里同步当前 Windows 端软件说明、架构、数据目录与发布信息。
> 当前版本：Win **0.12.42** / 插件 **0.58.37** / Web **1.85.6**

# FreedeckCY for Windows

Windows 桌面客户端，功能对齐 FreedeckCY Decky 插件与 Web 游戏库。

**当前版本：0.12.39**（2026-12-27 已发布；Web 清单 0.12.39 / GitHub Release `win-v0.12.39`）。0.12.39 游戏目录同步随机发现 / 每 15 秒自动换（对齐插件 0.58.33/0.58.37），配套 Web 1.85.6 的 `sort/seed` API；详见 [Windows 0.12.39 发布说明](https://github.com/hulong1989/freedeckCY/releases/tag/win-v0.12.39)。0.12.38 修复网盘扫码登录/下载并重建 cloud-helper（`f5302429…`）。

> **签名与升级注意**：0.12.37 起改用新自签代码签名证书（SHA1 `3FC74293A70316E1D7A603105D063C89F241A148`），0.12.37 客户端同时接受旧指纹 `EFBD86C2…9BDA` 与新指纹；0.12.36 及更早客户端的自动更新只认旧指纹，会拒绝 0.12.37 Setup，请手动下载 0.12.37 安装/覆盖。0.12.37 起自动更新恢复。

## 软件简介

FreedeckCY for Windows 是面向 PC 的游戏库与下载客户端：

- 浏览 Web 社区游戏目录（7000+ 条目）
- 从天翼 / 百度 / 夸克 / 迅雷网盘下载游戏
- 夸克扫码登录后递归解析文件夹分享，自动定位压缩包/文件并直接下载，不再打开网页窗口
- 下载中心：多任务、进度、速度、暂停/恢复/取消、重试、安装
- 本地游戏导入、压缩包安装、扫描游戏目录
- 10 个模拟器平台：FC / GBA / MD / NDS / 3DS / PS1 / PS2 / PSP / PS3 / Switch
- BIOS / 固件 / keys 管理与常见 BIOS 哈希识别
- 存档管理：平台存档、游戏级云存档上传/恢复、自动安全备份
- Steam 非 Steam 快捷方式、AppID、封面/图标写入
- 游戏更新检测与一键重新下载更新
- 夸克 / 迅雷网盘扫码登录，天翼扫码、百度网页登录
- Thunderstore Mod 市场（支持一键安装依赖）：自动匹配社区、搜索/详情/版本、选择目录安装、已安装列表与卸载
- Mod 市场内 N网搜索 / Steam 创意工坊快捷入口
- GameBanana（香蕉网）Mod 市场：游戏匹配、搜索/分页、详情/文件选择、zip/7z/rar 安装
- 社区评分、评论、推荐/不推荐
- FreedeckCY 账号登录与云存档同步
- 安全自动更新：签名清单、SHA256、Authenticode 校验、失败重试与日志
- 目录封面代理、自动生成封面兜底

Web 系统：https://your-freedeckcy-server.example

## 技术架构

```text
Electron 主进程（electron/*.cjs）
├─ IPC → React 渲染层（ui/）
├─ Web 目录 / 账号 / 云存档 / 社区 / 更新 API
├─ 本地游戏库与安装（local-store.cjs）
├─ 下载队列（download-manager.cjs）
├─ 云盘解析与辅助进程（cloud-manager.cjs + cloud-helper）
├─ 模拟器 / BIOS / 配置（emulator-*.cjs、bios-manager.cjs）
├─ 存档与游戏级云存档（save-manager.cjs、game-save-manager.cjs）
├─ Steam 快捷方式（steam-manager.cjs）
└─ 自动更新（updater: Ed25519 + SHA256 + Authenticode）
```

- **IPC-only**：不再运行本地 FastAPI/Python HTTP 服务。
- **云盘 helper**：PyInstaller 打包的 `freedeck-cloud-helper.exe`，负责天翼 / 百度 / 夸克 / 迅雷分享解析与登录辅助。
- **本地数据**：`%LOCALAPPDATA%\freedeckCY-win\electron-data`

## 目录

```text
win/
  electron/           Electron 主进程、preload、各能力模块
  ui/                 React + Vite 渲染层
  cloud_helper/       云盘 helper 源码与 PyInstaller 构建
  tools/              7za.exe 等内置工具
  installer/          NSIS 安装脚本
  release/            手动组装/签名后的 Windows 构建产物
```

## 开发

```powershell
cd F:\app\freedeck\win
pnpm --dir ui install
pnpm --dir ui build
pnpm start
```

构建安装包：

```text
构建 UI
→ 组装 release/freedeckCY/resources/app
→ 7z 打包便携版
→ makensis 生成 Setup.exe
→ signtool 签名并校验
→ 上传 Web 资产并发布签名更新清单
```

## 本地数据

```text
%LOCALAPPDATA%\freedeckCY-win\electron-data\
  settings.json          下载/安装目录等设置
  installed.json         已安装游戏
  downloads.json         下载任务
  emulators.json         模拟器安装记录
  emulator-config/       模拟器配置
  emulator-saves/        模拟器存档
  save-backups/          存档安全备份
  game-saves.json        游戏级云存档目录配置
  account.json           FreedeckCY 账号 token（DPAPI 加密）
  cloud-auth.json        云盘登录凭据
  update.log             自动更新日志
```

## 安全

- 更新清单 Ed25519 验签，安装器 SHA256 + 签名指纹校验
- 云盘 Cookie / 账号 token 不写入日志
- 解压路径与安装路径校验，拒绝路径穿越
- 本地下载文件大小/哈希校验
- 云存档恢复前自动创建 `.freedeckcy-bak-*` 备份
