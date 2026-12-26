# Decky Plugin Store 上架适配清单（v0.58.32）

> 核对日期：**2026-12-18**（Asia/Shanghai）。适用仓库：<https://github.com/hulong1989/freedeckCY>。
> v0.58.27（2026-12-19）品牌更新：用户可见名与 `plugin.json` `name` 改为 `FreedeckCY`；插件目录仍 `freedeckCY/`。
> 本文档是上架前清单与风险评估，**不是审核通过证明，也不构成提交授权**。
> **当前结论：NO-GO —— 现在不要向 decky-plugin-database 提交 PR。** 原因见 §0 与 §8：
> 项目自述的**盗版资源分发**是内容合规硬阻断；Store 源码构建的**运行时缺失**尚未解决；
> **AI/LLM 声明**、实机测试与若干审核说明项也都还没完成。
> 截至本日期，本项目**未提交、未获 Store 审核**；本文件任何"通过"字样都只指本地文件级自检。

生态基线（2026-12-18 核对）：Decky Loader **4.0.0**（2026-12-16 发布）、`@decky/ui` **5.0.4**、
`@decky/api` **1.2.0**、SteamOS **3.9.8**（2026-12-09 稳定版）；本次适配后的 `pnpm-lock.yaml` 为
lockfileVersion **9.0**。外部规则会变化，提交前请重新核对文末链接。

---

## 0. 一分钟结论

| 维度 | 现状 | 判断 |
|---|---|---|
| 元数据 / banner | `plugin.json` 的 `publish.image` → `docs/store-banner.png`（1280x720 PNG，约 210 KiB）；tags / description 已复核 | ✅ 文件级通过 |
| 结构 / Store CLI 构建 | 已移除 `backend/`（会导致 CLI 0.0.7 报错）与模板 `defaults/defaults.txt`；Node 回退迁到 `py_modules/node_fallback/` | ✅ 已修（未跑真实 Store CI，见 §3.3） |
| defaults 布局 | Store 构建把 `defaults/` 内容**铺平到插件根**；已用 `py_modules/store_paths.py` 做两布局回退 | ✅ 已修（新增测试） |
| LICENSE | BSD-3-Clause，占位版权已改为 `FreedeckCY contributors`，保留模板原始版权 | ✅ |
| 第三方声明 | `THIRD_PARTY_NOTICES.md` 已补；Release 里 aria2 的 GPL 文本仍缺 | ⚠️ Release 前待补 |
| **运行时** | `defaults/runtime/` 被 gitignore；Store CI 只 checkout git → zip 里没有 aria2c/7zz → 下载/解压不可用 | ❌ **硬阻断**（方案 A/B 未落地，§6） |
| **内容合规** | README 自己声明"属于盗版资源分发"；核心功能是网盘游戏资源下载 | ❌ **极可能被拒；先取得维护者确认**（§8.1） |
| **AI / LLM** | wiki 明文拒绝 LLM-based 插件；PR 模板要求勾选"生成式 AI 未写大部分代码" | ❌ **必须人工如实确认**（§8.2） |
| 实机测试 | 未做；预编译动态链接的 7zz 很可能要求 SteamOS **Preview** 通道测试 | ❌ 未满足 review 前置 |
| **总判断** | | **❌ NO-GO，暂缓提交** |

---

## 1. 规则依据（2026-12-18 读取）

- Store 提交指南：<https://wiki.deckbrew.xyz/en/plugin-dev/submitting-plugins>
  - 通过给 `SteamDeckHomebrew/decky-plugin-database` 的 `plugins/<name>` 加 **submodule 指向本仓库 commit** 提交 PR；
    更新时把 submodule 指到新 commit。
  - 必须公开仓库；必须带 `LICENSE` 或 `LICENSE.MD`；**保留模板原 LICENSE 的版权行**；
    **不允许 private 仓库、"black-box" 二进制、故意混淆的代码**（minified JS 与固件类二进制 case-by-case）。
  - 审核 checklist 还包括：清理未使用的 `backend/`、`assets/`、`defaults/`；**`defaults/defaults.txt` 必须删除**；
    `pnpm-lock.yaml` 为 `lockfileVersion: 9.0`；检查 NPM 依赖名与 `remote_binary`；逐个跟进外链/远程代码。
- 审核与测试：<https://wiki.deckbrew.xyz/en/plugin-dev/review-and-testing>
  - 有 custom backend 或动态链接依赖的预编译二进制 → 必须 SteamOS **Preview** 通道实机测试；
    纯 Python + React 插件 → Stable/Beta 即可。必须有第三方测试报告。
  - 审核会检查 `package.json` 的 `remote_binary`（我们没有使用）与 NPM 包名规范。
- Store 数据库 CI：<https://github.com/SteamDeckHomebrew/decky-plugin-database/blob/main/.github/workflows/build-plugins.yml>
  - 使用 pnpm **9.4.0**；下载 **Decky CLI 0.0.7**；执行
    `sudo $(which decky) plugin build -b -o /tmp/output -s directory plugins/$plugin`，**从源码重建**；
    PR 触发时 CI 把 `package.json.version` 临时改成 `<version>-<sha7>`；`publish.tags` 含 `dnu` 的插件不自动上传。
  - 新版 PR 模板：<https://github.com/SteamDeckHomebrew/decky-plugin-database/blob/main/.github/PULL_REQUEST_TEMPLATE/plugin_addition.md>。
- Decky CLI 0.0.7 源码（`src/plugin.rs` / `src/cli/plugin/build.rs`）与 121 个线上 Store zip 的目录探测（见 §3.3、§6）。
- AI/LLM 条款原文（submitting-plugins）：
  > "No. We do not accept any plugin that uses any LLM based code ... Any LLM focused plugins will be rejected outright and there will be no appeals."
- PR 模板要求勾选：
  > "Generative AI was NOT used to write a majority of the code I am submitting."
  > "NOT FOLLOWING A TEMPLATE MAY RESULT IN YOUR PR BEING DENIED FOR SUSPECTED AI USAGE!"
- Ethical Considerations（wiki）明确禁止 keyshop 链接；**条文没有单独写一句"禁止盗版"**，但审核会审查功能、外部资源与法律合规性，见 §8.1。

---

## 2. 提交机制与 Store CI 的行为（与本仓库直接相关）

1. Fork `decky-plugin-database`，在 `plugins/` 下加 submodule 指向 `hulong1989/freedeckCY` 的某个 commit，提 PR；**不是上传 zip**。
2. CI 从 submodule checkout 源码（只会拿到 **git 跟踪的文件**），在 Ubuntu + Docker builder 里构建前端与打包。
3. CLI 0.0.7 的 zip 白名单（`zip_plugin`）：
   - 必收：`LICENSE`、`main.py`、`package.json`、`plugin.json`、`README.md`、顶层 `*.py`；
   - 目录：`dist/`（必需）、`bin/`、`defaults/`、`py_modules/`（存在才收）；
   - **不会收**：`docs/`、`tests/`、`scripts/`、`assets/`、`THIRD_PARTY_NOTICES.md`、`CHANGELOG*`、`catalog-json/`、`submissions/` 等。
   - 注意：**`defaults/` 内容会被 strip 掉 `defaults` 前缀、铺平到插件根**（`zip_path` 里的 `strip_prefix("defaults")`）。
     对 121 个线上 Store 最新 zip 做 Range 目录探测（120 个成功、1 个请求失败）：成功的 120 个**均无**顶层 `defaults/`；
     `defaults.txt`、`assets/` 等出现在插件根（如 Activity、MagicPods、MuraDeck、Decky-Framegen）。
4. CI 在 PR 上把 `package.json.version` 临时改为 `0.58.25-<sha7>` 再构建/提交 testing store；**不要自己把 hash 写进版本号**。
5. 通过审核后由 Store 上传/发布；之后更新同样是 bump submodule。

**审核 checklist 中我们会被问到的点**：`defaults/` 下所有文件是否都在用、`assets/` 是否该删、
`defaults/defaults.txt` 是否删了、外部 URL 与远程代码是否合理、是否有 root、二进制来源与许可证。
本次已处理的见 §3.3；仍需人工确认的见 §8.3。

---

## 3. 仓库逐项对照（结构 / 元数据 / 构建）

### 3.1 `plugin.json` 与 banner

| 字段 | 当前值 | 说明 |
|---|---|---|
| `name` | `FreedeckCY` | v0.58.27 起由 `freedeckCY` 改为品牌大小写；线上 Store 唯一性需按新名重新确认（2026-12-18 旧名未见同名）；`plugin_directory` 仍 `freedeckCY` |
| `author` | `Panyiwei` | 需能回答"original author / authorized maintainer"（PR 模板第一项） |
| `flags` | `[]` | **无 `root`**；详见 §5 |
| `api_version` | `1` | Decky Loader 4.0.0 仍接受 1；见 §3.2 |
| `publish.tags` | `["downloader", "cloud", "utility", "steam-deck"]` | 未含 `dnu`（含 `dnu` 会被 CI 跳过上传） |
| `publish.description` | 去掉"Windows 与"后的 Steam Deck 描述：`Steam Deck 游戏库：天翼/百度/夸克/迅雷网盘下载、模拟器、BIOS、云存档、社区评价与自动更新。` | 不夸大；但"网盘下载"本身即 §8.1 的合规风险点，不应为了过审而隐藏 |
| `publish.image` | `https://raw.githubusercontent.com/hulong1989/freedeckCY/main/docs/store-banner.png` | 文件 1280x720 PNG、约 210 KiB；由 `assets/logo.png` + Pillow 生成（生成脚本未入库）。**需先推到 main 才能访问** |

- banner 放在 `docs/store-banner.png`（不放 `assets/`，避免 review 对 assets 目录的清理要求；`assets/logo.png` 仍保留）。
- `plugin.json` 未添加 `remote_binary` 配置；`package.json` 的 NPM 包名 `freedeckcy` 合法。
- **v0.58.27 品牌 / identity 变更**：`name` 由 `freedeckCY` 改为 `FreedeckCY`（Decky 插件列表显示名）；`plugin_directory` / zip 顶层目录 / 设置与数据目录仍为 `freedeckCY`，既有数据不丢。Decky Loader 4.0 按 `plugin.json` `name` 查找/索引插件；从 ≤v0.58.26（自动更新仍传旧 name）首次升级可能需重启 Decky Loader，或用「从文件安装」重装一次后重启。商店若曾按旧名收录，需按新名重新登记（当前未提交，NO-GO 结论不变）。

### 3.2 构建与依赖（2026-12-18 适配后）

- 构建：`pnpm install` → `pnpm build`（`rollup -c`，`@decky/rollup`）。Store builder 会自行安装并重建 `dist/`；
  仓库里已由前端适配工作流重建 `dist/index.js`（`node --check` 通过）。
- 当前锁定：`@decky/ui` **5.0.4**（`^5.0.4`）、`@decky/api` **1.2.0**（`^1.2.0`）、`rollup` 4.53.3、
  `typescript` 5.6.2、`react-icons` 5.3.0、`tslib` 2.7.0；`pnpm-lock.yaml` 为 **9.0**。
  - Decky Loader 4.0.0 适配：兼容最新 `@decky/ui` 5.x，源码用 Loader 注入的 `DFL` / `SP_REACT` / `SP_JSX`，
    内联 `connect` 使用 API v2（兼容 Loader 3.3.1 与 4.0.0；不用 v3 tabsHook）；**不把 React/@decky/ui/api 打进 bundle**。
  - 2026-12-19 全量 pytest（v0.58.27）：**4751 passed / 10 skipped**（Python 3.12.14 与 3.14.11 均通过；含品牌一致性测试 8 条；此前 v0.58.26 为 4743 passed / 10 skipped）。
  - 2026-12-19 全量 pytest（v0.58.28）：**4754 passed / 10 skipped**（Python 3.12.14 与 3.14.11 均通过；新增 i18n 语言门控 harness 与未安装 Mod 区修复测试）。
  - 2026-12-19 全量 pytest（v0.58.30）：**4768 passed / 10 skipped**（Python 3.12.14 与 3.14.11 均通过；新增弹窗关闭可达性静态契约 13 条 + Steam 工坊 harness 场景 24 checks）。
  - 2026-12-21 全量 pytest（v0.58.32）：**4789 passed / 10 skipped**（Python 3.12.14；新增 R1/R4/R5/R3 审计遗留修复与 Web 1.85.2 missing_pwd 同步测试 21 条；backup harness 466 checks、mod_config harness 575 checks、i18n harness 60 checks、link_health harness 303 checks）。
  - `@decky/ui`/`@decky/api` 是 LGPL-2.1，由 Loader 提供，插件不打包、不修改。
- `pnpm-lock.yaml` 必须留在 git 中（Store 的 `pnpm install` 依赖它可复现，review 要求 lockfileVersion 9.0）。
- 没有 custom backend：根级 `main.py` + `py_modules/` 是 Decky Python 后端；`backend/` 不再存在（原因见 §3.3）。

### 3.3 本轮修掉的 3 个 Store 构建阻断（证据）

1. **`backend/` 无 Dockerfile → Decky CLI 0.0.7 直接拒绝构建**
   - CLI `src/plugin.rs::find_custom_backend`：`backend/` 存在但无 `backend/Dockerfile` → 返回 `Err(...)`；
     `Builder::new` 里 `Plugin::new(...).expect("Could not create plugin")` 会 panic。
   - 原 `backend/` 只有 3 个 Node 回退 JS，没有 Dockerfile；它不是 custom backend。
   - 处理：移到 **`py_modules/node_fallback/`**（`tianyi_share_resolver.js`、`tianyi_cloud_upload.js`、`tianyi_cloud_upload.cjs`）。
     同步 `py_modules/tianyi_client.py` 的 `_JS_*_RELATIVE_PATH`、`scripts/package.sh` 的 `PACKAGE_DIRS` 与校验、测试与文档。
     `git grep backend/` 已无运行时路径残留（仅保留说明性注释）。
2. **`defaults/defaults.txt`**：模板占位文件，review wiki 明确要求删除；已删除（代码/测试无引用）。
3. **`defaults/` 在 Store 构建被铺平到插件根** → 运行时资源路径失效
   - 新增 **`py_modules/store_paths.py`**（`defaults_candidates` / `resolve_defaults_path`：`defaults/<rel>` 优先，`root/<rel>` 回退），
     接入 8 个模块：`aria2_manager`、`seven_zip_manager`、`tianyi_client`（node）、`save_manifest`（Ludusavi 清单）、
     `tianyi_http`（library UI）、`catalog_flow`（目录种子）、`game_catalog`、`diagnostics_flow`。
   - 新增 `tests/test_store_layout.py`（7 个用例）：在 tmp 里构造"defaults 内容全在根、无 defaults/ 目录"的模拟 Store 布局，
     验证以上查找回退成功，且两种布局同时存在时仍优先 `defaults/`（GitHub Release 行为不变）。
   - 迁移后：`defaults/ludusavi/...`、`defaults/tianyi_catalog/...`、`defaults/tianyi_library_ui/...`、`defaults/runtime/...`
     在 Store zip 中会出现在根的 `ludusavi/`、`tianyi_catalog/`、`tianyi_library_ui/`、`runtime/`，上述回退都能命中。

> ⚠️ 尚未在真实 Store CI 跑过（本机无 Docker）。**PR 前务必在 Linux + Docker 用 Decky CLI 0.0.7 实际跑一次
> `decky plugin build -b -o /tmp/output -s directory <plugin>` 并解包核对**；本文件只给出源码级证据。
> 同时留意：修掉 `backend/` 后，`assets/logo.png` 仍在（review 对 `assets/` 只允许特殊用途的清理要求，可能被要求解释/删除）；
> `defaults/` 里其余文件（ludusavi / tianyi_catalog / tianyi_library_ui / runtime）都在用。

---

## 4. 许可证

- 根 `LICENSE`：**BSD-3-Clause**；版权行已从模板占位
  `Copyright (c) 2024, Hypothetical Plugin Developer` 改为 `Copyright (c) 2024-2026, FreedeckCY contributors`，
  并保留 `Original Copyright (c) 2022-2024, Steam Deck Homebrew`（Store 要求保留原模板版权）。
- `package.json.license` = `BSD-3-Clause`，与 LICENSE 一致；README「许可」已补第三方声明与上架文档链接（未改版本号行/CHANGELOG）。
- 新增 **`THIRD_PARTY_NOTICES.md`**：运行时二进制、vendored 代码（Vue 3.5.28、python-qrcode 8.2、ValvePython/vdf 3.4、
  Ludusavi manifest、curl.se CA bundle）、Python/前端依赖的许可证、来源与 SHA-256。
- 仍需处理的合规点（详见 `THIRD_PARTY_NOTICES.md` §5）：
  - **aria2 GPL-2.0-or-later 文本缺失**：`defaults/runtime/aria2/<arch>/` 没有 COPYING（上游 zip 未带，脚本跳过）。
    分发 Release（含运行时）前必须补 GPL 文本、OpenSSL 例外与源码获取方式；
  - Vue 只在文件头有 MIT 声明、`py_modules/vdf/` 无 LICENSE 文件 → 建议补 `LICENSE` 文件；
  - `THIRD_PARTY_NOTICES.md` 不在 Store CLI zip 白名单里，也不在 `scripts/package.sh` 的 zip 文件列表里；
    README 里链接了它（README 会进 zip），如要求许可证声明随包分发，需要把声明放入 `defaults/` 或 README（**未做**）。
  - Release zip 中的 7z `License.txt`、node `LICENSE` 由 `scripts/fetch_runtime.sh` 带到 `defaults/runtime/...`；
    Store 构建没有 runtime，也就暂时没有 GPL/LGPL 二进制分发（但这正是 §6 的未解问题）。
- 依赖的许可证见 `THIRD_PARTY_NOTICES.md`；PR 模板要求勾选 "I have abided by the licenses ... including attaching license notices where appropriate"（需人工确认）。

---

## 5. 隐私、网络与权限 / 无 root

### 5.1 无 root

- `plugin.json.flags = []`，没有 `root` / `_root`；不请求 Decky root 进程。
- 代码扫描到 `main.py` 的 **可选提权回退**（只警告，不阻断）：`_restart_steam_best_effort` 在"已经是 root"时才尝试
  `runuser`/`sudo -u <目标用户>`；普通 deck 用户路径是 `systemctl --user restart steam-launcher.service`。
  `os.geteuid()` 共 11 处相关命中（含 `sudo` 字面量），审核会看到，需解释"无 root flag、仅在 root 下才有 sudo 回退、不持久化提权"。
  没有 `pkexec`/setuid；插件不写 `/etc`；`/etc/ssl/...` 只是读取 CA 路径候选。
- 写路径集中在用户目录（`~/.local/share/freedeckCY/`、`~/Downloads`、游戏/模拟器安装目录、Steam 用户配置、`/tmp/freedeckcy.log`）。
  插件**默认不自动重启 Steam**（设置里可选，默认关闭）。

### 5.2 本地数据与隐私

- 数据目录：`~/.local/share/freedeckCY/`（`state.json` 目录 0700 / 文件 0600，含登录 Cookie；退出登录会清除对应登录态）。
  `tianyi/state.json` 存设置、任务、云存档索引；另有 `community.json`、`game_profiles.json`、`library_prefs.json`、备份等。
- 日志：默认 `/tmp/freedeckcy.log`（可用 `FREEDECKCY_LOG_FILE`），0600，5 MB × 3 轮转；Cookie/Token 在日志/诊断/错误中脱敏；
  诊断包导出前再做一次脱敏（登录 Cookie / OpenAPI token 不导出）。
- 插件**未见 telemetry/analytics/Sentry 等 SDK**（grep 级检查，不是审计）；无第三方统计上报。
- 本地服务仅监听 `127.0.0.1:59271`，校验 Host/Origin，不做 `Access-Control-Allow-Origin: *`；`share_url` 只接受
  `cloud.189.cn` / `*.189.cn` / `pan.baidu.com`。
- TLS：默认使用内置 CA（`py_modules/cacert.pem`，curl.se/Mozilla）并校验证书；存在**显式环境变量**才关闭校验的排障开关
  （`FREEDECK_BAIDU_INSECURE_TLS`、`FREEDECKCY_QR_INSECURE_TLS`、`FREEDECKCY_UPDATE_INSECURE_TLS`，默认关闭），
  以及个别历史 TLS 回退分支。审核可能追问，需准备说明；不要在默认路径关闭校验。

### 5.3 网络 / 外部资源（审核会逐个看）

- 网盘 API：天翼 `cloud.189.cn` / `api.cloud.189.cn`；百度 `pan.baidu.com` 及 Passport/OpenAPI；夸克、迅雷 API。
- **默认目录/更新服务器**：`py_modules/config.py` 里的 `_BUILTIN_CATALOG_DATA` 是 base64 + XOR 编码的地址
  （解码后是 `http://<IP>:8088/catalog.csv`，**明文 HTTP**）；README 还在"设置页不显示真实地址"。
  - 风险：① "deliberately obfuscated code" 条款可能被踩；② 明文 HTTP（目录有 Ed25519 签名 + SHA/ETag，能防篡改但不加密）；
    ③ 审核会要求解释。用户可通过 `catalog_url` / `FREEDECKCY_CATALOG_CSV_URL` 覆盖。
  - 建议：提交前改为 HTTPS 域名直配、去掉编码隐藏；至少准备书面说明。检查器只给 `policy_catalog_transport` **WARN**。
- 其他外链：GitHub API/Release（更新回退、emulator 官方包）、Thunderstore / GameBanana / Nexus、Steam Web API、封面图源等。
- 插件内更新（审核说明项）：优先 `GET <目录服务器>/api/update/latest` + `.json.sig`（**Ed25519 验签**）+ 资产 **SHA256**；
  服务器不可用回退 GitHub Release（用 release asset digest / `.sha256`，**不是** Ed25519）；更新包下载到 `~/Downloads` 后
  调 Decky 原生安装器。Store 安装后仍可能被 Plugin 自带更新器覆盖成 GitHub Release 包 → **必须向审核说明**并确认可否接受。
  Store CI 在 PR 上会加 `-<sha7>` 后缀（`_parse_version` 会忽略该后缀）；提交时注意版本比较语义。

---

## 6. 运行时缺失（`defaults/runtime`）与两种方案

### 6.1 现状（硬阻断）

- `defaults/runtime/` 被 `.gitignore` 忽略（`defaults/runtime/` 也已在 checker 校验）；运行时由 `scripts/fetch_runtime.sh` 下载：
  - x86_64/aarch64 `aria2c` 1.37.0（静态 musl，来自 abcfy2/aria2-static-build）；
  - x86_64/aarch64 `7zz` 26.06（官方，动态链接 glibc）；
  - `node` 24.22.3 可选（仅 `make runtime` 默认 / JS 回退；v0.48.0 起默认 Release 不含）。
  - 版本与 SHA-256 见 `THIRD_PARTY_NOTICES.md` §2 与 `scripts/fetch_runtime.sh` 顶部常量。
- **Store CI 只 checkout git 跟踪的文件**，`defaults/runtime` 不在 git → 构建出的 zip 没有运行时。
  即使 §3.3 的路径回退已修好，`Aria2Manager` / `SevenZipManager` 找不到 aria2c/7zz 时只能回退系统命令
  （SteamOS 默认没有）→ 下载/解压不可用（"下载组件不可用"/"解压组件不可用"）。
- 现有 GitHub Release（`dist-artifacts/` 不在 git；由 release workflow 上传）的 zip 是**带运行时**的；
  手动安装/Release 渠道当前可用（路径仍是 `defaults/runtime/...`；已兼容）。
- checker 会输出 `store_build_runtime` **WARN**；如果有人在仓库里跟踪了 `defaults/runtime`，它会变成 PASS（并给 `runtime_tracked` WARN 提醒）。

### 6.2 方案 A：把运行时放进仓库（让 Store 源码构建带上）

- 做法：把 x86_64（Steam Deck；aarch64 是否一起看维护者）`aria2c` + `7zz`（+ 对应 License/COPYING、`runtime-manifest.txt`）提交进
  `defaults/runtime/`，并去掉 `.gitignore` 对应行；Store zip 会把它们铺平到 `runtime/<...>`（`store_paths` 已能回退到根）。
  也可以只对 `runtime` 目录放行（或检查 `git add -f` 后的跟踪校验）。**不要用 Git LFS**（Store CLI 的 submodule checkout 未必拉 LFS）。
- 代价/风险：仓库 +~17 MB（x86_64 only；两架构 ~34 MB；node 不建议带，240 MB）；`git` 历史膨胀；违反当前 `.gitignore` 约定；
  review 对 "black-box binaries" 的审查 → 必须附上游源码链接、构建来源、SHA-256、完整许可证文本；
  GPL/LGPL 义务（源码获取、许可证）必须满足；Store 是否接受随仓库二进制要**先问维护者**（wiki 允许 case-by-case）。
- 还需要：真机 SteamOS **Preview** 测试（7zz 是动态链接预编译二进制）；把 `runtime_license_texts` 的 WARN 清零。
- 优点：离线安装可用；不引入运行时下载代码；与 Release 形态一致。

### 6.3 方案 B：首次使用自动下载运行时（未实现，评估）

- 做法：在首次下载/解压前检测 `aria2c`/`7zz` 是否可用；缺失时从固定官方来源下载（复用 `fetch_runtime.sh` 的 URL/SHA-256 常量）、
  校验 SHA-256、chmod、显示进度/征得同意、保存到 `~/.local/share/freedeckCY/runtime/`（或 plugin 可写目录），
  失败则提示用户手动 `make runtime`。建议 DEFAULTS 优先仍在。
- 优点：Store zip 保持小；不把 GPL 二进制塞进仓库；符合现有"模拟器/固件按需下载"的模式；
  避免"仓库里放二进制"的 black-box 审核。
- 风险/成本：必须联网才能用（SteamOS 用户网络不可用/被墙时失败）；新代码量不小（UI、进度、错误处理、离线测试）；
  涉及"远程下载可执行文件" → review 会追问可信来源、哈希、证书；GPL 义务/下载分发定性需要法务/维护者确认；
  CI 离线测试不能真的下载；需要处理并发/重复下载/磁盘空间。
- **建议**：先向 Store 维护者确认"A（带来源许可证的 FOSS 二进制入仓）"与"B（首次自动下载）"哪条可接受；
  在确认前不要在 PR 里赌。两种方案都不改变"预编译二进制"的测试分类 → 都准备 Preview 通道实机测试。
  **本任务未实现 A 或 B**；checker 的 `store_build_runtime` 持续 WARN。

---

## 7. 仓库体积、大文件与依赖锁

- 受版本控制的源码（2026-12-18 本次适配后）约 **26 MiB / 397 个文件**（不含 `.git` 与 ignored 文件；以实际 `git ls-files` 为准）。
  最大文件：`catalog-json/all.json` 4.65 MiB、`defaults/ludusavi/manifest.json.gz` 2.2 MiB、`dist/index.js.map` 1.68 MiB、
  `dist/index.js` 1.03 MiB、`src/index.tsx` 0.88 MiB；没有超过 GitHub 100 MB 限制的跟踪文件。
- **`defaults/runtime/` 不入 git**（本地 271 MB，其中 node 239 MB；x86_64 release 用到的 aria2c+7zz 约 17 MB）；
  **Release zip 不进 git**（`dist-artifacts/` 和 `*.zip` 已 ignore，发布在 GitHub Releases，附 `.sha256` 校验文件）。
  最新 v0.58.32 的 x86_64 / arm64 zip 各约 11 MB（本地 `dist-artifacts/` 只作核对）。
- Store 只按 §2 白名单打包，所以 `catalog-json/`、`docs/`、`tests/`、`submissions/`、`scripts/` 等大目录**不进 Store zip**；
  Store 构建需要 checkout 整个仓库（克隆成本）。`defaults/ludusavi` 与 `defaults/tianyi_catalog` 会进 Store zip（并铺平到根）。
- 依赖锁：`pnpm-lock.yaml` **lockfileVersion 9.0**，Store CI 用 pnpm 9.4.0 安装；`@decky/ui` 5.x 与 `@decky/api` 1.2.x 已在锁文件里
  （当前 `5.0.4` / `1.2.0`，2026-12-18）；不要写死旧 4.x 版本。`package.json` 的 `scripts.build` 必须保留。
- `package.json` 没有 `remote_binary`；NPM 名 `freedeckcy` 合法；未使用 `packageManager` 字段（Store CI 自己装 pnpm）。

---

## 8. 合规 / 内容阻断与人工确认项（必读）

### 8.1 版权 / 盗版资源分发 —— **硬阻断，极可能被拒**

- README 自己的免责声明已写明（原文）：
  > "本项目从互联网收集游戏资源分享链接，属于**盗版资源分发**，违反云盘服务条款，也涉及版权风险。…不建议也不认可在实际设备上部署使用。请支持正版。"
- 插件核心路径（目录 → 四网盘下载 → 解压/安装 → Steam 快捷方式）就是分发盗版游戏资源；目录种子/`catalog-json` 都是相关数据。
- Store wiki 的 Ethical Considerations 明文禁止的是 **keyshop**（G2A 等）链接，**没有**逐字写"盗版禁止"；但审核会看功能与外部资源，
  且 Store 要求插件合法合规。**我们的判断：在现行政策与法律风险下，极可能被拒绝。**
- **行动**：在提交 PR **之前**，先通过 Store/Decky Discord 或 issue **取得维护者明确的政策确认**（最好书面/可引用）。
  不要为了过审删除免责声明、隐藏"盗版"字样或美化描述——这属于误导审核，也会留下不可信标签。
  在得到肯定答复前，本仓库的推荐状态是**不提交**。本文件不声称已获准、已通过审核，也不保证"一定被拒"。

### 8.2 AI / LLM 条款 —— **必须人工如实确认**

- wiki 原文：**"No. We do not accept any plugin that uses any LLM based code … Any LLM focused plugins will be rejected outright and there will be no appeals."**
- PR 模板要求勾选：**"Generative AI was NOT used to write a majority of the code I am submitting."**
  并警告不按模板可能因"疑似 AI 使用"被拒。
- 本仓库历史很长、改动量很大；是否"大部分代码由生成式 AI 写成"**脚本无法判断，必须由提交者对历史如实评估**。
  如果不能诚实地勾选该项，就不应提交（不要虚假勾选）。
- 该条款的"LLM-based code / LLM focused plugin"措辞比"是否依赖 LLM 功能"更宽，建议一并请维护者澄清本项目的适用性。

### 8.3 其他需要人工向审核说明 / 确认的点

| 点 | 风险 | 建议 |
|---|---|---|
| `_BUILTIN_CATALOG_DATA` 编码 + 默认 `http://IP:8088` | 违反"deliberately obfuscated code"精神；明文 HTTP | 改 HTTPS 直配/去掉编码，或书面说明（§5.3） |
| 插件内自更新 + GitHub 回退 | 绕 Store 发布；审核要求解释 | 说明 Ed25519/SHA256 与安装路径；确认是否应与 Store 版共存 |
| `main.py` 的 sudo 回退 | reviewer 会 grep 到 | 说明 flags 无 root、仅 root 下回退（§5.1） |
| TLS 排障开关/回退 | 审核会追问 | 说明默认开启校验、仅环境变量显式开启（§5.2） |
| 预编译二进制（aria2 静态/7zz 动态） | 黑盒与测试通道 | 附来源/构建/许可证/SHA；准备 Preview 测试（§6） |
| 外部 URL 很多（4 网盘/模拟器/Mod/Steam/目录服务器） | 远程资源审查 | 整理清单；确认无恶意/盗号；遵守各站 ToS |
| `assets/logo.png` | review 对 assets 清理要求 | 说明是设计素材/README；必要时删除（banner 已移至 docs） |
| `defaults/` 其他文件 | 是否都在用 | 都是（ludusavi、catalog seed、library UI、runtime）；`defaults.txt` 已删 |
| 游戏目录/封面/标题数据版权 | 内容版权 | 与 §8.1 一并请维护者确认 |
| 版本号：`0.58.25` 未 bump | Store 要求"bump version" | 本次不改版本/发布；提交前由 owner 决定 |
| `dnu` tag | 会被 CI 跳过上传 | 确认 `publish.tags` 不含 `dnu`（当前不含） |
| 旧 Node 回退 | 默认 Python 路径可工作 | Node 24.22.3 仅作回退，默认 Release 不带；审核可问 |

---

## 9. 手动安装、签名/校验与更新关系

| 渠道 | 包来源 / 布局 | 校验 | 更新方式 |
|---|---|---|---|
| **Decky Store** | `decky-plugin-database` submodule → Store CI 源码构建的 zip；**无 runtime**（当前）；`defaults` 内容铺平到根 | Store 的 hash；PR 版被 CI 加 `-<sha7>` 后缀 | Store/Loader 审核更新；PR 合并后生效 |
| **GitHub Release 手动安装** | `dist-artifacts` 上传的 `freedeckCY-v<ver>[-arm64].zip`；**含 runtime**（默认无 node）；保留 `defaults/` 布局 | 同目录 `.sha256` 校验值；README 指引 | 重新下载 zip → Decky「从文件安装」 |
| **源码打包** | `make runtime`（下载到 `defaults/runtime`）+ `make package` | `fetch_runtime.sh` 的 SHA-256、脚本自检 | 自己重打 |
| **插件内更新** | `/api/update/latest` 签名清单或 GitHub Release；装到 `~/Downloads` 后调用 Decky 原生安装器 | 自有服务器：Ed25519 + SHA-256；GitHub 回退：asset digest/.sha256（**无 Ed25519**） | 可能覆盖 Store 版/手动版（见 §5.3 / §8.3） |

- **没有代码签名/GPG 签名**：Release 提供的是 `.sha256` 校验文件（完整性，不是发布者身份）；插件 zip 本身未签名。
  Ed25519 只用于**目录 CSV 与更新清单**（公钥内置在 `py_modules/catalog_signature.py`）。
- 手动安装（Release，带 runtime）仍然是目前唯一"功能完整"的分发方式；Store 版在解决 §6 前不可用。
- **不要混淆两套布局**：Store zip 无 `defaults/` 目录；Release zip 有。`store_paths.py` 已让代码兼容两者；
  `tests/test_store_layout.py` 覆盖 Store 扁平布局。
- 所有手动安装/更新包/Store 版都来自同一 `package.json.version`；**本次不改版本、不 commit/push、不打 tag、不提交 PR**。
  提交时由 owner 决定 bump version 与 tag。

---

## 10. `scripts/check_store_compatibility.py` 检查项

运行（只依赖 Python 标准库，Python 3.9+ 可跑）：

```bash
python3 scripts/check_store_compatibility.py          # 文本输出；0=无 FAIL，1=有 FAIL，2=参数/路径错误
python3 scripts/check_store_compatibility.py --json   # JSON（repo/strict/ok/summary/checks）
python3 scripts/check_store_compatibility.py --strict # WARN 也当失败（退出 1）
python3 scripts/check_store_compatibility.py --repo <仓库根>
```

`--json` 的结构：`{repo, strict, ok, summary:{pass,warn,fail}, checks:[{id,category,status,detail}]}`。
`ok = fail==0 且（非 strict 或 warn==0）`；**默认模式下政策项只 WARN，退出码仍 0**。

| id | 检查 |
|---|---|
| `plugin_json` | `plugin.json` 存在、合法 JSON 对象 |
| `plugin_metadata` | `name`/`author` 非空；`api_version == 1`；`flags` 为数组且不含 `root`/`_root` |
| `plugin_publish` | `publish.tags` 非空字符串数组、`description` 非空、`image` 为 http(s) URL |
| `plugin_store_image` | `publish.image` 必须等于 `…/main/docs/store-banner.png` 的 raw URL |
| `store_banner` | `docs/store-banner.png` 存在、PNG、1280x720、1 KiB–4 MiB（>2 MiB 给 WARN） |
| `package_json` | `name`/`version`/`license` 非空、`scripts.build` 非空 |
| `dist_index` | `dist/index.js` 存在且非空 |
| `license_file` | `LICENSE` 存在 |
| `license_consistent` | `package.json.license` 与 LICENSE 文本一致；版权含年份；无占位版权（Hypothetical Plugin Developer 等） |
| `license_original_copyright` | 是否保留 Decky 模板原始版权（Steam Deck Homebrew）——缺失只 WARN |
| `readme_license_source` | README 同时有 LICENSE + BSD 3-Clause，并有仓库地址 + Freedeck 上游 fork 来源 |
| `readme_store_links` | README 是否链接 `THIRD_PARTY_NOTICES.md` 与 `docs/STORE_SUBMISSION.md`——缺失只 WARN |
| `gitignore` | `.gitignore` 忽略 `node_modules` 与 `defaults/runtime` |
| `pnpm_lockfile` | `pnpm-lock.yaml` 存在且 lockfileVersion 为 9.x |
| `backend_layout` | `backend/` 不存在（或无 Dockerfile 时 FAIL，因 CLI 0.0.7 会拒绝）；`py_modules/node_fallback/` 3 个 JS 齐全 |
| `defaults_placeholder` | `defaults/defaults.txt` 不存在（review wiki 要求删除） |
| `flattened_defaults` | `py_modules/store_paths.py` 存在；8 个 defaults 读取模块引用它（Store 扁平布局回退） |
| `runtime_local` | 本地 `defaults/runtime/` 是否有 x86_64/aarch64 的 aria2c/7zz（仅提示，缺失只 WARN） |
| `runtime_license_texts` | 7z `License.txt`、node `LICENSE` 是否齐；aria2 GPL 文本缺失 → WARN |
| `runtime_tracked` | 用 `git ls-files` 看 `defaults/runtime` 是否被跟踪（非 git / 被跟踪只 WARN） |
| `store_build_runtime` | Store 源码构建是否带 runtime：未跟踪 → WARN（**当前硬阻断**，§6） |
| `policy_root_scan` | 随包代码里 `sudo`/`pkexec`/`doas`/`euid`/`chmod 777`/`chown` **只 WARN** |
| `policy_secret_scan` | 疑似硬编码 token/密码/私钥/AWS/GitHub token **只 WARN** |
| `policy_privacy_scan` | 个人 home 路径/邮箱（允许 `/home/deck` 等默认名）**只 WARN** |
| `policy_catalog_transport` | 发现 `_BUILTIN_CATALOG_DATA` base64/XOR 编码目录地址 → WARN |
| `policy_self_update` | 发现 `/api/update/latest` 自更新 → WARN |
| `policy_piracy` | README 出现 盗版/piracy 等词 → WARN（**内容阻断提示**） |
| `policy_ai_llm` | 恒 WARN：提醒 wiki AI 条款 + PR 模板勾选，需人工确认 |
| `store_docs` | `THIRD_PARTY_NOTICES.md` 与 `docs/STORE_SUBMISSION.md` 存在且非空 |

**当前真实仓库预期**：**0 FAIL**；WARN 为 `runtime_license_texts`、`store_build_runtime`、`policy_root_scan`、
`policy_catalog_transport`、`policy_self_update`、`policy_piracy`、`policy_ai_llm`（政策/运行时项）。
`--strict` 会因这些 WARN 退出 1，属预期。

**不检查（不能替代）**：真实 Store CI / CLI 构建是否成功、运行时是否真能跑、网络与权限是否合规、
许可证法律意见（GPL/LGPL 义务）、内容/版权/政策是否被接受、AI 声明是否真实、Steam Deck 实机测试、
Store 维护者审核。检查器全部是启发式/文件级；PASS **不等于** Store 通过。

---

## 11. 提交前行动清单（Go / No-Go）

**必须先做（P0，未完成前不要提 PR）**

- [ ] **政策确认**：向 Store 维护者确认盗版资源内容是否能上架（§8.1）；不能得到肯定就保持不提交。
- [ ] **AI/LLM 如实确认**：评估 PR 模板的 "Generative AI was NOT used …" 能否诚实地勾选（§8.2）。
- [ ] **运行时方案**：与维护者确认 A/B 哪条可行，并落地（§6）；`store_build_runtime` WARN 清零。
- [ ] **真实构建验证**：Linux + Docker 跑 Decky CLI 0.0.7 `plugin build -b -o /tmp/output -s directory <plugin>`；
      解包确认 zip 结构（无 `backend/`、无 `defaults.txt`、资源布局、发布后 `publish.image` 可达）。
- [ ] **Steam Deck 实机测试**：按 review 要求（有预编译动态链接 7zz → **Preview** 通道；第三方测试报告）。
- [ ] 请维护者确认 obfuscated/HTTP 目录地址、自更新、sudo 回退等说明项（§8.3）是否可接受。

**工程/材料补齐（P1）**

- [ ] Release zip 补 aria2 GPL 文本 + OpenSSL 例外 + 源码获取方式；补 Vue/vdf 的 LICENSE 文件（§4）。
- [ ] 确认 `THIRD_PARTY_NOTICES.md` 的随包分发方式（当前不在 Store zip / Release zip 的收件白名单里）。
- [ ] 处理 §8.3 中 review 可能要求的清理：`assets/logo.png`、目录地址改 HTTPS/去编码、自更新与 Store 的关系说明。
- [ ] PR 前 bump 版本（由 owner 决定；本次没改），`pnpm build` 生成最新 `dist/` 与 sourcemap，跑全量 pytest 与 checker。
- [ ] Fork `decky-plugin-database`，在 `plugins/freedeckCY` 加指向本仓库 commit 的 submodule；严格按 `plugin_addition.md` 模板提交 PR（先做两个别的 PR 测试可选，但模板 Checklist 要如实填）。

**本次任务范围内已完成（供核对）**

- [x] `plugin.json` `publish.image` → `docs/store-banner.png`；banner 1280x720；tags/description 微调。
- [x] `LICENSE` 占位版权修复；README 许可段补第三方声明与上架文档链接。
- [x] `THIRD_PARTY_NOTICES.md`、`docs/STORE_SUBMISSION.md`、`scripts/check_store_compatibility.py`、`tests/test_store_layout.py`、`tests/test_store_compatibility.py`。
- [x] 修 `backend/` → `py_modules/node_fallback/`、删 `defaults/defaults.txt`、修 Store 扁平 defaults 路径（`store_paths.py` + 8 模块）。
- [x] 未改版本号 / 未 commit / 未 push / 未提 PR / 未部署。

---

## 12. 参考链接（2026-12-18 核对）

- <https://wiki.deckbrew.xyz/en/plugin-dev/submitting-plugins>
- <https://wiki.deckbrew.xyz/en/plugin-dev/review-and-testing>
- <https://github.com/SteamDeckHomebrew/decky-plugin-database>
- <https://github.com/SteamDeckHomebrew/decky-plugin-database/blob/main/.github/workflows/build-plugins.yml>
- <https://github.com/SteamDeckHomebrew/decky-plugin-database/blob/main/.github/PULL_REQUEST_TEMPLATE/plugin_addition.md>
- <https://github.com/SteamDeckHomebrew/cli/tree/0.0.7>（`src/plugin.rs`、`src/cli/plugin/build.rs`）
- <https://github.com/SteamDeckHomebrew/decky-loader/releases/tag/v4.0.0>
- <https://www.npmjs.com/package/@decky/ui/v/5.0.4>、<https://www.npmjs.com/package/@decky/api/v/1.2.0>
- Store 插件索引（用于确认名称/扁平布局）：<https://plugins.deckbrew.xyz/plugins>
- 许可证与二进制来源：`THIRD_PARTY_NOTICES.md`、`scripts/fetch_runtime.sh`
