# Third-Party Notices / 第三方组件声明

本文件汇总 freedeckCY 仓库中分发或使用的第三方组件、它们的许可证与来源，供用户、发布包接收方和 Decky Plugin Store 审核参考。
核对日期：**2026-12-18**（对应插件版本 **0.58.25**）；依赖升级后请同步更新本文件。

- 本项目自身以 [BSD-3-Clause](LICENSE) 发布（保留 Decky 插件模板的原始版权声明）。
- 本文件**不是法律意见**，也不代替各组件许可证原文。若本文件与许可证原文不一致，以许可证原文为准。
- 运行时二进制**不在 git 仓库中**（`defaults/runtime/` 被 `.gitignore` 忽略，由 `scripts/fetch_runtime.sh` 下载），
  只出现在 GitHub Release 的 x86_64 / arm64 zip 中；Decky Store 的源码构建**不会**包含它们。
- 更新前端依赖后，请以 `pnpm-lock.yaml` 的解析结果为准复核下一节；新增 vendored 代码或二进制时请补一行。

## 1. 随仓库分发 / 进入源码构建的第三方内容

| 组件 | 版本 | 仓库位置 | 许可证 | 来源与说明 |
|---|---|---|---|---|
| Vue | 3.5.28 | `defaults/tianyi_library_ui/vue.global.prod.js` | MIT | 文件头保留 `(c) 2018-present Yuxi (Evan) You and Vue contributors`；上游 <https://github.com/vuejs/core>。用于本地天翼书库登录桥页面。 |
| python-qrcode（vendored，有本地删改） | 8.2 | `py_modules/qrcode/` | BSD-3-Clause | 上游 <https://github.com/lincolnloop/python-qrcode>；许可证原文在 `py_modules/qrcode/LICENSE`，本地修改记录在 `py_modules/qrcode/VENDORED.md`。 |
| ValvePython/vdf | 3.4 | `py_modules/vdf/` | MIT | 上游 <https://github.com/ValvePython/vdf>；`Copyright (c) 2015 Rossen Georgiev`。用于读写 Steam VDF。仓库内未单独放 LICENSE 文件，提交 Store 前建议补入。 |
| Ludusavi manifest | 数据快照（53,549 条，`defaults/ludusavi/README.md` 记录） | `defaults/ludusavi/manifest.json.gz` | MIT | 上游 <https://github.com/mtkennerly/ludusavi-manifest>（由 <https://github.com/mtkennerly/ludusavi> 维护）；许可证原文在 `defaults/ludusavi/LICENSE`。仅用于本地存档路径匹配。 |
| Mozilla CA 根证书包 | `cacert.pem`（文件头：2026-11-05，mk-ca-bundle 1.35） | `py_modules/cacert.pem` | MPL-2.0（Mozilla CA 数据） | 来源 <https://curl.se/docs/caextract.html>，证书数据来自 Mozilla NSS，由 curl 的 `mk-ca-bundle.pl` 生成。**它不是 PyPI `certifi` 包里的文件**（见 §3 的 certifi 条目）。文件头保留生成时间与 SHA256。 |
| 游戏目录种子数据 | — | `defaults/tianyi_catalog/catalog-seed.csv.gz`、`catalog-json/`、`submissions/` | 项目数据，不属于上述软件许可证 | 由本项目/社区整理的游戏标题、平台、网盘分享链接等元数据；游戏名称、封面与商标归各自权利人，项目不主张对其拥有版权。 |

## 2. 运行时二进制（不提交 git；仅供 GitHub Release zip 与本地 `make runtime`）

以下文件由 `scripts/fetch_runtime.sh` 从固定版本下载，并用脚本内置的 SHA-256 强校验（`scripts/fetch_runtime.sh` §下载源）。
`defaults/runtime/` 不进版本库；**Decky Store CI 从 git 源码构建，因此不会包含这些文件**，下载与解压会不可用（见 [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md) §6）。

### 2.1 aria2（`aria2c`）

- **版本 / 许可证**：1.37.0，**GPL-2.0-or-later**，并附 OpenSSL 链接例外（见上游 `COPYING` / `LICENSE.OpenSSL`）。
- **来源**：静态 musl 构建来自 <https://github.com/abcfy2/aria2-static-build>（release tag `1.37.0`），上游源码 <https://github.com/aria2/aria2>。
- **文件**：`defaults/runtime/aria2/<arch>/aria2c`（ELF，statically linked）。
- **下载资产 / SHA-256**（与 `scripts/fetch_runtime.sh` 一致）：

| 架构 | 上游资产 | SHA-256 | 大小（本地核验） |
|---|---|---|---|
| x86_64 | `aria2-x86_64-linux-musl_static.zip` | `80e577dc58348b96da46dd12d326bc99794b5021be395a3e890f2d67c8790c22` | 14,096,008 B |
| aarch64 | `aria2-aarch64-linux-musl_static.zip` | `99a057bd383a28f1d5fab6e8cc5f6f3ed4172f5e65c59548242e965454d654c1` | 14,455,008 B |

> ⚠️ **许可证合规缺口（待办）**：上游 zip 未附带 GPL 文本，`fetch_runtime.sh` 的 `install_optional_licenses` 会跳过；
> 因此当前 Release zip 里 `defaults/runtime/aria2/<arch>/` **没有 COPYING**。分发 aria2 二进制前必须随包补上
> GPL-2.0 原文、OpenSSL 例外文本与对应源码获取方式（可用 <https://github.com/aria2/aria2/blob/master/COPYING> 与同一 release）。
> 本文件里的链接不能替代 GPL 要求的许可证文本。

### 2.2 7-Zip（`7zz`）

- **版本 / 许可证**：26.06，**LGPL-2.1-or-later** 为主；部分代码带 **unRAR license restriction**，另有 **BSD-3-Clause** / **BSD-2-Clause** 代码；
  以随包 `License.txt` 原文为准。
- **来源**：官方 <https://github.com/ip7z/7zip/releases/tag/26.06>；项目主页 <https://www.7-zip.org/>。
- **下载地址**：`7z2606-linux-x64.tar.xz` / `7z2606-linux-arm64.tar.xz`（与 `scripts/fetch_runtime.sh` 一致）。
- **文件**：`defaults/runtime/7z/<arch>/7zz`（ELF，dynamically linked；**不是**静态链接）与随附的 `defaults/runtime/7z/<arch>/License.txt`。

| 架构 | SHA-256 | 大小（本地核验） |
|---|---|---|
| x86_64 | `f94066e93f9a807547a3bff1021b3ec79d5ea4f57dfead018e9698182ad283b5` | 2,878,024 B |
| aarch64 | `798bf71d3e2c33ae098c32965b9868e1b4ae8bfaeeba9bed06d9eabceffcd1a4` | 2,465,160 B |

### 2.3 Node.js（可选，默认 Release 不含）

- **版本**：24.22.3；**许可证**：MIT（并包含其 `LICENSE` 中列出的第三方组件许可）。
- **用途**：分享解析 / 云存档上传的 JS 回退实现。v0.48.0 起默认 Release **不含** Node（云操作走纯 Python）；
  本地 `make runtime` / `fetch_runtime.sh` 不指定 `--only` 时仍会下载，CI 运行时任务也会验证。
- **来源**：`https://nodejs.org/dist/v24.22.3/node-v24.22.3-linux-x64.tar.xz` / `...-linux-arm64.tar.xz`；上游 <https://github.com/nodejs/node>。
- **文件**：`defaults/runtime/node/<arch>/bin/node` 与 `defaults/runtime/node/<arch>/LICENSE`。
- **SHA-256**（`scripts/fetch_runtime.sh`）：

| 架构 | SHA-256 |
|---|---|
| x86_64 | `a7ec1b37e6ff9d187e4198c5b6df9a4eb1c74dd31804fb3bac55cc4ceca1ac01` |
| aarch64 | `8f9c2a55879e9705cb285b6cdd649d95df642c6720f052cb30f300d2677da99f` |

### 2.4 运行时 SHA / 清单的维护

- 上述 SHA-256 常量与版本号定义在 `scripts/fetch_runtime.sh` 顶部；下载后强校验，失败会删除并重下。
- `defaults/runtime/runtime-manifest.txt` 记录本地已安装组件的版本（当前为 `aria2=1.37.0`、`7z=26.06`）。
- 需要更新版本时，请同时改 `scripts/fetch_runtime.sh`、本文件、`tests/test_packaging_runtime.py` 等测试与发布说明。

## 3. Python 运行期依赖（不随插件打包）

插件后端运行在 **Decky Loader 自带的 Python**（Decky Loader 4.0.0 为 Python 3.14.x）中，由 Decky 环境提供下列库；
本仓库不重分发它们。`requirements-dev.txt` 只为本地测试/静态检查声明同一批包。

| 组件 | 许可证 | 来源 / 说明 |
|---|---|---|
| aiohttp | Apache-2.0 | <https://github.com/aio-libs/aiohttp>；异步 HTTP 客户端/服务端，由 Decky Python 环境提供；`requirements-dev.txt` 也声明用于测试。 |
| yarl | Apache-2.0 | <https://github.com/aio-libs/yarl>；URL 解析（aiohttp 依赖链）；`requirements-dev.txt` 显式声明。 |
| certifi | MPL-2.0 | <https://github.com/certifi/python-certifi>；仅在 `baidu_client.py` 中作为**可选** CA 回退动态 import。当前仓库内置的是 curl.se 的 `cacert.pem`，不是 certifi 文件（见 §1）。 |
| Python | PSF-2.0 | <https://docs.python.org/3/license.html>；由 Decky Loader 提供解释器与标准库。 |

**开发/测试专用（不进任何插件包）**：`pytest`（MIT）、`pytest-asyncio`（Apache-2.0）、`ruff`（MIT）、`mypy`（MIT）、`PyYAML`（MIT，仅 `scripts/fetch_ludusavi_manifest.py` 使用）。
`scripts/check_store_compatibility.py` 只用 Python 标准库。

## 4. 前端依赖（pnpm 锁定；`@decky/ui` / `@decky/api` 由 Loader 提供）

直接依赖（2026-12-18 适配后，兼容最新 `@decky/ui` 5.x 系列；以 `pnpm-lock.yaml` 为准）：

| 组件 | 锁定版本 | 许可证 | 作用 / 来源 |
|---|---|---|---|
| `@decky/ui` | 5.0.4（`^5.0.4`） | LGPL-2.1 | Decky 前端 UI 库；<https://github.com/SteamDeckHomebrew/decky-frontend-lib>。运行时由 Decky Loader 注入（`DFL` 全局），**不打包进 `dist/index.js`**。 |
| `@decky/api` | 1.2.0（`^1.2.0`） | LGPL-2.1 | 与 Loader 通信的 API；<https://github.com/SteamDeckHomebrew/loader-api>。由 Loader 注入，**不打包**。 |
| `react-icons` | 5.3.0 | MIT | <https://github.com/react-icons/react-icons>；图标组件，会进入 `dist/index.js`。 |
| `tslib` | 2.7.0 | 0BSD | <https://github.com/microsoft/tslib>；TypeScript 运行时辅助。 |
| React / ReactDOM | 运行时由 Loader 提供（lockfile 中 `react@18.3.1` 为 `react-icons` 的 peer） | MIT | <https://github.com/facebook/react>；源码使用 Loader 注入的 `SP_REACT` / `SP_JSX`，不作为独立包打进插件。 |
| `@decky/rollup` | 1.0.2 | BSD-3-Clause | <https://github.com/SteamDeckHomebrew/decky-rollup>；构建工具，不随包。 |
| `rollup` | 4.53.3 | MIT | <https://github.com/rollup/rollup>；构建工具，不随包。 |
| `typescript` | 5.6.2 | Apache-2.0 | <https://github.com/microsoft/TypeScript>；构建工具，不随包。 |
| `@types/react` / `@types/react-dom` / `@types/webpack` | 19.1.1 / 19.1.1 / 5.28.5 | MIT | 仅类型声明，不随包。 |
| `@rollup/rollup-linux-x64-musl` | 4.53.3 | MIT | Rollup 的原生可选依赖，仅构建期使用。 |

- 构建期传递依赖（rollup 插件等）与完整版本树见 `pnpm-lock.yaml`；主要是 MIT / ISC / BSD / Apache-2.0 类宽松许可证。
- `@decky/ui` 与 `@decky/api` 为 LGPL-2.1：插件不修改它们，也不把它们打进本插件分发包；如后续改为内联打包，需要重新评估 LGPL 义务。
- `dist/index.js` 与 `dist/index.js.map` 是构建产物，会随 Release / Store 包分发；其中内联的第三方代码（如 react-icons、tslib）适用各自的 MIT / 0BSD 许可。

## 5. 已知缺口与提交 Store 前的动作（2026-12-18）

1. **aria2 GPL 文本缺失**：见 §2.1；Release 发布前补 `COPYING` 与 OpenSSL 例外、源码链接/提供方式。
2. **`THIRD_PARTY_NOTICES.md` 不在构建产物里**：Decky CLI 的 `zip_plugin` 只收 `LICENSE`、`main.py`、`package.json`、`plugin.json`、`README.md`、
   顶层 `*.py` 以及 `dist/`、`py_modules/`、`defaults/`（`bin/` 可选），**不会**收本文件；`scripts/package.sh` 也只收 `LICENSE` 与 `README.md`。
   目前 README 已链接本文件；如要求许可证声明必须随之分发，需要把本文件复制进 `defaults/` 或将相应条目写进 README（尚未做，需人工决定）。
3. **Vue / vdf 的许可证原文未随仓库文件放全**：Vue 只在文件头保留 MIT 声明；`py_modules/vdf/` 无 LICENSE 文件。建议随仓库补 `LICENSE` 文件。
4. 本表未逐一列出 `pnpm-lock.yaml` 的传递依赖；审核如要求完整清单，可按 lockfile 生成（`pnpm licenses list`）。
5. 游戏目录/封面等第三方内容与商标不属于代码许可证范围；**内容合规模糊点（盗版资源）见 [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md) §8，不能靠本文件解决。**
