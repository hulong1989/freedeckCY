> Web 系统源代码不在本仓库；这里同步当前 Web 服务端软件说明、接口能力与部署信息。
> 当前版本：Web **1.85.6** / 插件 **0.58.36** / Win **0.12.41**

# FreedeckCY Web 系统

FreedeckCY 的 Web 服务端，为 Windows 客户端与 Steam Deck Decky 插件提供统一的游戏目录、账号、云存档与更新分发。

**当前版本：1.85.6**
**线上地址：<https://<your-freedeckcy-server>>**

- **1.85.6**：`/api/catalog/search` 新增 `sort=discover` + `seed`（blake2b 稳定打乱，同 seed 分页稳定）；Windows 0.12.39 游戏目录默认随机发现并每 15 秒自动换。

## 软件简介

- **社区游戏目录**：7000+ 游戏条目，支持天翼 / 百度 / 夸克 / 迅雷网盘来源
- **游戏提交与审核**：公开提交表单、链接识别、草稿保存、管理员审核入库
- **封面系统**：Steam CDN / SteamGridDB / libretro GitHub 代理 / 自动生成封面；导入目录时自动继承旧封面
- **账号与云存档**：公开账号登录、按账号/游戏隔离的存档库、跨设备上传与恢复
- **社区**：评分、评论、点赞、举报与管理员治理
- **共享配置**：启动配置提交/审核/发现
- **客户端更新分发**：插件 x86_64/ARM64 与 Windows 便携版/安装版清单、Ed25519 签名、资产下载
- **管理后台**：目录管理、审核、评论/举报、用户、备份、审计、存储概览
- **链接健康（1.81.0–1.84.0）**：公开只读查询 API（`/api/catalog/link-health`）、管理端链接健康中心（导入 / 筛选 / 删除 / 自动上报）、服务端自动定时检查与内置 checker（`link_health_checker/`，1.84.0 起）
- **链接健康（1.85.5 已部署）**：checker 新增合法状态 `missing_pwd`（链接可打开，但目录缺少提取码）；插件 0.58.36 已同步白名单与「缺少提取码」红色风险标签/自动选源。

## 目录

```text
freedeck-submit-web/
  app.py                  FastAPI 主服务
  submission_core.py      提交/目录核心逻辑
  static/                 公开首页、管理端、样式与脚本
  data/                   catalog.csv、SQLite、云存档、更新清单
  tools/                  Web 升级脚本
  tests/                  后端测试
```

## 快速启动

### 1. 准备目录

```bash
cd freedeck-submit-web
mkdir -p data
# 首次可选：导入插件仓库的现有目录
curl -L -o data/catalog.csv https://raw.githubusercontent.com/hulong1989/freedeckCY/main/defaults/tianyi_catalog/freedeckcy_catalog.csv
cp .env.example .env
# 修改 .env：ADMIN_USERNAME / ADMIN_PASSWORD / SECRET_KEY
```

如果 `data/catalog.csv` 不存在，Docker 版本会从 `seed/catalog.csv` 自动初始化（当前线上 7753 条资源）；也可以登录后台用「上传替换目录 CSV」覆盖。

### 2. Docker

```bash
docker compose up -d --build
curl http://127.0.0.1:8080/api/health
```

默认只监听 `127.0.0.1:8080`，请用 Nginx/Caddy 做 HTTPS 反代，不要把 8080 直接暴露到公网。

### 3. Nginx 示例

```nginx
server {
    listen 443 ssl http2;
    server_name submit.example.com;

    ssl_certificate     /etc/letsencrypt/live/submit.example.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/submit.example.com/privkey.pem;

    client_max_body_size 64m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
```

## 使用

- 玩家页：`https://submit.example.com/`
  - 品牌首页 + 实时目录统计
  - 「游戏目录」可搜索标题/英文名/game_id、按平台筛选；只展示元数据，不返回下载链接
  - 提交表单分区填写，自动识别天翼/百度链接、名称查重、草稿自动保存、提交编号复制
- 管理页：`https://submit.example.com/<admin-path>`
  - 用 `.env` 里的管理员用户名/密码登录
  - 侧边栏：仪表盘 / 提交审核 / 游戏目录 / 插件更新 / 社区管理 / 配置分享 / 账号管理 / 系统
  - 仪表盘聚合目录、待审核、通过/拒绝、评论/举报/封禁/待审配置/用户统计与平台分布
  - 提交审核支持状态 tabs、搜索、通过/拒绝确认弹窗
  - 目录 CSV 支持拖拽上传与进度；插件更新支持 x64/ARM64 双包拖拽上传
  - 配置分享：管理员审核玩家共享的启动配置，通过后玩家端按 game_id 浏览/下载/应用；
    1.13.0 起公开页支持评分、兼容性标签、适配版本与最新/热门排序，后台卡片展示评分与标签
- 插件设置：
  - 设置 → 路径 → 游戏目录
  - 填 `https://submit.example.com/catalog.csv`
  - 保存目录地址
  - 点「更新游戏列表」

## Windows 一键安装包（推荐）

适用：Windows Server / Windows 10/11，有公网 IP，不使用 80 端口。
安装程序首次运行需要联网下载 Python 和 pip 依赖。

1. 解压到无中文、无空格的目录，例如：

   ```text
   D:\freedeck-submit-web
   ```

2. 双击：

   ```text
   install.bat
   ```

3. 安装程序会自动：

   - 检查 8088 端口
   - 检测/下载 Python 3.12
   - 创建 `.venv` 并安装依赖
   - 生成 `.env`、管理员随机密码、`SECRET_KEY`
   - 从 `seed/catalog.csv` 初始化服务器目录
   - 注册 Windows 计划任务，开机自启
   - 放行 Windows 防火墙 8088
   - 启动并检查 `/api/health`
   - 在项目目录生成 `INSTALL_INFO.txt`（含后台地址和密码）

4. 完成后访问：

   ```text
   https://<your-freedeckcy-server>/
   https://<your-freedeckcy-server>/<admin-path>
   ```

5. 插件目录地址：

   ```text
   https://<your-freedeckcy-server>/catalog.csv
   ```

如果 8088 被占用，用记事本打开 `install.bat`，把：

```bat
set "PORT=8088"
```

改成其他端口，再双击安装。

### 手动启动/停止

安装完成后服务由 Windows 计划任务管理：

```text
任务计划程序 → FreedeckSubmitWeb
```

也可以停止任务后双击 `start.bat` 前台运行排查，默认监听 `0.0.0.0:8088`。
如需用反向代理，先设置环境变量再启动：

```bat
set HOST=127.0.0.1
set PORT=8080
start.bat
```

### 卸载

双击：

```text
uninstall.bat
```

只删除计划任务和防火墙规则，`data/` 和 `.env` 保留。要彻底删除，再手动删除项目目录。

## 小皮面板部署

小皮新版 Linux 面板支持 Python 项目；老版 Windows phpStudy 只管理 PHP，需要自己装 Python。

### 小皮 Linux 面板

1. 上传项目到 `/www/wwwroot/freedeck-submit-web`
2. 面板「Python 项目」或 SSH 启动：
   ```bash
   cd /www/wwwroot/freedeck-submit-web
   cp .env.example .env
   nano .env
   bash start.sh
   ```
   `start.sh` 会自动建 venv、装依赖、监听 `127.0.0.1:8080`。
3. 面板「网站」新建站点，开启 **反向代理**：
   ```text
   目标 URL：http://127.0.0.1:8080
   ```
4. 申请 SSL，访问 `/` 和 `/<admin-path>`。

如果面板 Python 项目需要填写启动命令：

```bash
bash /www/wwwroot/freedeck-submit-web/start.sh
```

工作目录填项目目录。

### Windows phpStudy / 小皮 Windows

1. 安装 Python 3.12，勾选 Add to PATH。
2. 解压项目，例如 `D:\freedeck-submit-web`。
3. 双击 `start.bat` 测试；第一次会创建 `.venv`、安装依赖，之后监听 `http://127.0.0.1:8080`。
   - 关闭窗口会停止服务；正式部署请先成功运行一次，再注册 Windows 服务。
4. 让它常驻（任选）：
   - NSSM 注册成 Windows 服务：
     ```cmd
     nssm install FreedeckSubmit "D:\freedeck-submit-web\start.bat"
     nssm set FreedeckSubmit AppDirectory "D:\freedeck-submit-web"
     nssm start FreedeckSubmit
     ```
   - 或用任务计划程序设置开机启动。
5. 小皮站点使用 **Nginx**，在站点配置里加反向代理：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8080;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Proto $scheme;
   }
   ```
6. 小皮面板申请 SSL，访问 `/<admin-path>` 登录。

> Windows 下如果 `python` 命令不可用，把 Python 安装目录和 `Scripts` 加入 PATH，或把 `start.bat` 里的 `python` 改成绝对路径。

### 小皮反代注意

- 站点必须启用 Nginx 反向代理到 `127.0.0.1:8080`
- 不要在小皮里把站点根目录指向项目目录（会被当静态文件）
- `.env` 会被自动读取；修改后重启 Python 服务
- 端口 8080 只绑定 127.0.0.1，公网只开 80/443

## 忘记管理员密码

在服务器上右键以管理员身份运行：

```text
reset-password.bat
```

输入新密码后会自动：

- 停止服务
- 更新 SQLite 中的管理员密码哈希
- 同步更新 `.env` 里的 `ADMIN_PASSWORD`
- 重新启动服务并检查健康状态

不会删除提交记录。

## 数据文件

```text
data/
├── catalog.csv            # 服务器唯一目录，审核通过后追加（含 executable_name）
├── submissions.sqlite3    # 待审核/已处理提交；社区评论/点赞/举报/封禁表；启动配置分享/举报表
├── catalog.csv.lock       # CSV 写锁
└── catalog.csv.meta.json  # 插件下载元数据（可选）
```

请定期备份整个 `data/`。


## 插件更新接口（1.3.0+）

插件会优先从本服务器检查更新，不再依赖 GitHub：

- `GET /api/update/latest`：公开更新清单，Ed25519 签名
- `GET /api/update/latest.json.sig`：清单签名
- `GET /api/update/asset/{filename}`：公开更新包下载
- `GET /api/admin/update`：读取当前清单（管理员）
- `POST /api/admin/update/asset/{filename}`：上传更新包（管理员）
- `POST /api/admin/update/publish`：发布版本（管理员）

后台 `/<admin-path>` 登录后，在「插件更新」面板填写版本号、说明，选择 x86_64 / ARM64 两个 zip，点击「上传并发布更新」。

也可以在电脑上运行：

```bash
python tools/publish_update.py \
  --server https://<your-freedeckcy-server> \
  --admin-path <admin-path> --username admin \
  --version 0.26.42 --notes "插件更新" \
  --x64 freedeckCY-v0.26.42.zip \
  --arm64 freedeckCY-v0.26.42-arm64.zip
```

更新清单和资产保存在 `DATA_DIR/updates`，升级不会删除。

## CSV 下载限制（1.8.2+）

- 公共页不提供 `catalog.csv` 下载入口，也不再展示目录文件地址。
- 插件同步所需的目录端点在服务器内部保持可用；若要求彻底关闭公开下载，需要给插件增加 `catalog_url` token 参数或 IP 白名单后再启用。
- 管理后台仍可通过已认证的「游戏目录」页维护/导出目录，不面向匿名访客。

## 接口可见性（1.8.1+）

- **不提供公开 API 文档**：`/openapi.json`、`/docs`、`/redoc` 均返回 404；公共页不展示 API 入口。
- `/robots.txt` 禁止抓取 `/api/` 与后台路径；API/后台响应带 `X-Robots-Tag: noindex, nofollow`。
- 管理接口必须管理员 session 或 `ADMIN_TOKEN` Bearer；后台路径不公开链接。
- 插件运行所必需的最小端点（`/catalog.csv`、`/catalog.csv.sig`、`/api/update/latest`、`/api/update/asset/*`、`/api/community/*`）保持可用，但不在页面/文档中宣传；如需要可再加 IP 白名单或 API token 网关。

## 公开目录搜索 / 管理仪表盘接口（1.8.0+）

- `GET /api/catalog/search?q=&platform=&limit=20&offset=0`
  - 公开搜索目录，只返回元数据：`game_id/title/platform/categories/provider/has_baidu/has_tianyi`，**不返回下载链接**
  - `q` 匹配 title/game_id/categories/package_name；`platform` 取 `pc/gba/psp/nds/ps1/fc/md/3ds/ps2/ps3/switch`
  - 返回 `{ok,total,limit,offset,items,platforms,catalog_updated_at}`；非法平台 400
- `GET /api/catalog/meta` 增加 `platforms`（各平台条数）与 `version`（Web 版本）
- `GET /api/admin/dashboard`（管理员 session / Bearer）
  - 一次返回 `version/catalog.rows+platforms+updated_at/submissions.pending+approved+rejected/community.comments+comments_today+reports_open+bans+likes/users.total+active/update.version+published`
  - 审核员访问 403；前端会自动降级为公开 meta/stats + 可见提交列表

## 社区评论/点赞接口（1.5.0+，1.7.0 扩展）

插件详情页使用，匿名调用，无需登录。`device_id` 只是客户端生成并持久化的匿名标识，用于区分「我的」评论/反应，**不是认证凭据**。

- `GET /api/community/game/{game_id}?device_id=...&sort=latest|hot`
  - 返回 `{ok, game_id, sort, likes, dislikes, my_reaction, banned, comments, total_comments}`
  - `comments` 为最近 30 条未删除评论，每项含 `id/author/text/created_at/mine/likes/liked`
  - `sort=latest`（默认）按时间倒序；`sort=hot` 按评论点赞数倒序、同赞数再按时间倒序
  - `banned` 表示当前 `device_id` 是否处于有效封禁中（只限制发言类操作，不影响浏览）
- `POST /api/community/game/{game_id}/reaction`
  - JSON `{device_id, reaction}`，`reaction` 为 `like` / `dislike` / `none`
  - 同一设备同一游戏只保留一条反应，返回结构同上
- `POST /api/community/game/{game_id}/comments`
  - JSON `{device_id, author, text}`，`author` ≤ 40 字，`text` 1–500 字
  - 新评论对作者返回 `mine=true`，返回结构同上
- `DELETE /api/community/comments/{comment_id}`
  - JSON `{device_id}`，只能删除自己的评论，返回 `{ok:true,deleted:true}`
- `POST /api/community/comments/{comment_id}/like`
  - JSON `{device_id}`，切换点赞，返回 `{ok, comment_id, likes, liked}`
- `POST /api/community/comments/{comment_id}/report`
  - JSON `{device_id, reason}`，`reason` 1–200 字；返回 `{ok:true, message:"已收到举报"}`
  - 同一 `device_id` 对同一评论重复举报幂等返回 `{ok:true, duplicate:true}`

管理端（登录 session 或 `ADMIN_TOKEN` Bearer；实际外部路径为 `/api/{ADMIN_PATH}/community/...`）：

- `GET /api/admin/community/comments?limit=100&offset=0&game_id=&query=`
  - 按时间倒序，含 `deleted` / `likes` / `report_count`；`query` 匹配评论内容/作者/game_id
- `DELETE /api/admin/community/comments/{comment_id}`（软删除）
- `GET /api/admin/community/reports?status=open&limit=100&offset=0`
  - 举报列表，含对应评论摘要 `text` / `author` / `game_id`；`status` 可为 `open` / `resolved` / `all`
- `POST /api/admin/community/reports/{id}/resolve`：标记已处理，记录 `resolved_by` / `resolved_at`
- `GET /api/admin/community/bans`：封禁列表
- `POST /api/admin/community/bans`：JSON `{device_id, reason, hours}`；`hours<=0` 永久封禁
- `DELETE /api/admin/community/bans/{device_id}`：解封
- `GET /api/admin/community/stats`：`{comments, comments_today, reports_open, bans, likes}`

防滥用：评论 5 次/分钟、100 次/天；反应 60 次/分钟；评论点赞 60 次/分钟/设备；举报 10 次/小时/设备；同设备 30 秒内重复文本拒绝。
有效期内被封禁的设备发表评论/反应/点赞/举报/删除评论会返回 403「该设备已被限制发言」。限流为进程内内存计数，多 worker/多实例不共享，重启后清零。

后台 `/<admin-path>` 登录后使用「社区管理」面板：查看统计卡片，按 game_id/关键字搜索评论，删除评论、封禁设备（弹窗填写原因与时长），处理举报，解封设备。所有操作走管理员 session，不在前端保存或暴露 `ADMIN_TOKEN`。

## 游戏启动配置分享（1.10.0+）

匿名玩家可分享某个游戏的启动配置（启动参数 / 模拟器参数 / 环境变量 / Proton 工具 / 备注），
**必须经管理员审核通过后才会公开**；其他玩家按 `game_id` 浏览、下载并应用到本地。

### 流程与数据

1. 客户端调用 `POST /api/profiles/share` 提交，写入 `shared_profiles`（`status=pending`）。
2. 管理员在后台「配置分享」页审核：通过（公开）/ 拒绝（记录原因）/ 隐藏（记录原因）/ 恢复。
3. 公开接口只返回 `status=approved` 的配置，且**绝不返回 `device_id` 与审核信息**。
4. 同一设备对同一配置重复举报幂等（`profile_reports` 唯一索引 `(profile_id, device_id)`）。
5. 1.13.0 起公开配置支持玩家评分（1–5 星，同设备覆盖）、兼容性标签与适配版本，并按最新/热门排序。
6. 旧库升级时自动建表/补列/建索引，不影响已有提交/社区/配置数据。

```text
shared_profiles   id, game_id, platform, emulator, author, device_id, launch_args, emulator_args,
                  env_json, proton_tool, notes, status(pending/approved/hidden/rejected),
                  created_at, updated_at, downloads, reviewed_by, reviewed_at, review_reason,
                  rating_sum, rating_count, compat_tags, tested_app_version   # 1.13.0 新增
profile_reports   id, profile_id, device_id, reason, created_at, status(open/resolved),
                  resolved_at, resolved_by
profile_ratings   profile_id, device_id, rating(1-5), created_at, updated_at
                  PRIMARY KEY(profile_id, device_id)                         # 1.13.0 新增
```

旧库启动时自动补列（`ALTER TABLE ADD COLUMN`）并建 `profile_ratings` 表，不破坏已有数据；
索引：`(game_id,status,updated_at)`、`(game_id,status,rating_sum,rating_count,downloads)`（热门排序）、
`(profile_id)`/`(device_id)`/`(profile_id,rating)`（评分）。

### 公开接口（匿名，无需登录）

- `POST /api/profiles/share`
  - JSON `{device_id, game_id, platform, emulator, author, launch_args, emulator_args, env, proton_tool, notes, compat_tags?, tested_app_version?}`
  - `device_id` 复用社区规范（8–128 位安全字符）；被封禁设备返回 403「该设备已被限制发言」
  - `env` 是字符串键值对象（最多 16 项），服务端会做危险变量过滤（见下）
  - `compat_tags`（1.13.0，可选）：数组，最多 5 个、每个 ≤20 字符；白名单为中文/英文/数字/空格与 `._+&/-`，
    空白归一、去重；非法字符或超长 400。`tested_app_version`（可选）：≤40 字符的单行文本
  - 返回 `{ok:true, id, status:"pending", message:"已提交，等待管理员审核"}`；限流 5 次/小时/设备+IP
- `GET /api/profiles/game/{game_id}?platform=&sort=latest|popular&limit=20&device_id=`
  - 只返回 `approved`；`limit` 1–50；`platform` 可选，非法平台 400；非法 `sort` 400
  - `sort=latest`（默认）按 `updated_at` 倒序（与 1.10–1.12 一致）
  - `sort=popular`：`score = rating_avg * min(rating_count, 5) + min(downloads, 100) * 0.05`，倒序；
    并列依次按 `rating_count`、`downloads`、`updated_at` 倒序。固定 SQL，无用户输入拼接
  - 可选 `device_id`：传入后每项返回该设备的 `my_rating`（未传/未评分为 0）
  - 返回 `{ok:true, items, total}`；item 字段：
    `id/game_id/platform/emulator/author/launch_args/emulator_args/env/proton_tool/notes/updated_at/downloads`
    + `rating_avg`（1 位小数）/`rating_count`/`my_rating`/`compat_tags`（数组）/`tested_app_version`
- `GET /api/profiles/{id}?device_id=`：仅 `approved` 可读，否则 404；返回 `{ok, ...item, item}`（字段同时平铺），
  同样带评分/标签字段；可选 `device_id` 返回 `my_rating`
- `POST /api/profiles/{id}/rate`（1.13.0）：JSON `{device_id, rating}`，`rating` 为 1–5 整数；仅 `approved`，否则 404；
  同设备重复评分覆盖（不重复计数），返回 `{ok, my_rating, rating_avg, rating_count}`；限流 30 次/分钟/设备+IP
- `POST /api/profiles/{id}/download`：JSON `{device_id}`，仅 `approved`；返回 `{ok, downloads}`；限流 60 次/分钟/设备+IP
- `POST /api/profiles/{id}/report`：JSON `{device_id, reason}`（reason 1–200），仅 `approved`；
  返回 `{ok, message}`；同设备重复举报返回 `{ok, message, duplicate:true}`；限流 10 次/小时/设备+IP
- 公开列表/详情均带 `Cache-Control: no-store`；非法 id/不存在 404；公开字段**不含** `device_id`、状态与审核信息

### 危险环境变量规则（服务端强制）

`env` key 大小写不敏感校验，命中即 400 并在 message 中说明 key：

- 拒绝精确名：`PATH`、`HOME`、`USER`、`SHELL`、`IFS`、`BASH_ENV`、`ENV`
- 拒绝前缀：`LD_`、`PYTHON`、`STEAM_COMPAT_`、`PROTON_`、`WINE`、`XDG_`
- key 必须匹配 `[A-Za-z_][A-Za-z0-9_]{0,63}`；value 必须是字符串、≤500 字符、去掉 NUL

### 管理接口（登录 session 或 `ADMIN_TOKEN` Bearer；外部路径 `/api/{ADMIN_PATH}/...`）

- `GET /api/admin/profiles?status=pending|approved|hidden|rejected|all&game_id=&query=&limit=100&offset=0`
  - 返回 `{ok, profiles, total, limit, offset, counts}`；`query` 匹配 game_id/作者/备注
  - profile 含 `id/game_id/platform/emulator/author/device_id/launch_args/emulator_args/env/proton_tool/notes/status/created_at/updated_at/downloads/report_count/review_reason`
    + 1.13.0 评分字段 `rating_avg/rating_count/compat_tags/tested_app_version`（供后台卡片展示）
- `POST /api/admin/profiles/{id}/approve`：通过并记录 `reviewed_by/reviewed_at`
- `POST /api/admin/profiles/{id}/reject`：JSON `{reason}`（可选，默认「未通过审核」）
- `POST /api/admin/profiles/{id}/hide`：JSON `{reason}`（可选，默认「已被管理员隐藏」）
- `POST /api/admin/profiles/{id}/restore`：`hidden/rejected → approved`，其他状态 409
- `GET /api/admin/profile-reports?status=open|resolved|all&limit=&offset=`：举报列表（含 profile 摘要）
- `POST /api/admin/profile-reports/{id}/resolve`：标记已处理，记录处理人/时间
- `DELETE /api/admin/profiles/{id}`：可选硬删除（同时删除其举报与评分记录，谨慎使用）
- `DELETE /api/admin/profiles/{id}/ratings`（1.13.0 可选）：清空该配置全部评分并重置 `rating_sum/rating_count`，
  返回 `{ok, deleted, rating_avg:0.0, rating_count:0}`（用于清理刷分/异常评分）
- `GET /api/admin/dashboard` 新增 `profiles: {pending, approved, hidden, reports_open}`；原有分区保持兼容（1.13.0 未改动）

后台登录后使用「配置分享」页：状态 tabs、搜索 game_id/作者/备注、统计卡、配置卡片（启动/模拟器参数、env key 列表、备注、JSON 展开）、
通过/拒绝/隐藏/恢复确认弹窗、配置举报列表与处理；仪表盘也有「待审配置」统计卡与快捷入口。
1.13.0 起配置卡片同时展示评分（★ 平均分 / 人数）、兼容性标签、适配版本；评分人数 >0 时可一键「清空评分」。

## 远程升级 Web 系统（1.6.0+）

1.6.0 **本身仍需手动部署一次**（上传升级包，管理员运行 `upgrade.bat`）。部署后，在 `.env` 配置重启命令，即可通过管理 API 升级后续版本：

```ini
# Windows（nssm 服务名按实际修改）
UPGRADE_RESTART_COMMAND=powershell -NoProfile -Command "Start-Sleep -Seconds 2; Restart-Service FreedeckSubmitWeb -Force"
# Linux systemd
# UPGRADE_RESTART_COMMAND=sleep 2; systemctl restart freedeck-submit-web
UPGRADE_ENABLED=1
```

CLI（本机运行，密码读 `FREEDECK_ADMIN_PASSWORD`）：

```bash
python tools/upgrade_web.py   --server https://<your-freedeckcy-server>   --admin-path <admin-path>   --zip dist/freedeck-submit-web-upgrade-1.13.0.zip
```

接口：

- `GET /api/{admin_path}/upgrade`：当前版本、是否启用、是否配置重启命令。
- `POST /api/{admin_path}/upgrade?sha256=<64位>`：原始 zip body；校验 SHA256 后只覆盖白名单代码文件，自动备份到 `data/backups/upgrade-<时间>/code`。
- 未配置 `UPGRADE_RESTART_COMMAND` 时返回 `restart_required=true`，需手动重启。
- 安全限制：仅管理员、32MB、路径穿越/符号链接/非白名单文件拒绝；`UPGRADE_ENABLED=0` 可关闭。

## 双网盘提交

提交表单分别填写：

- 天翼云盘链接
- 百度网盘链接

至少填一个；两个都填会生成两条目录记录（`server=t` / `server=b`），插件会合并为同一游戏并让用户选择下载源。

## 环境变量

| 变量 | 必填 | 说明 |
|---|---|---|
| `ADMIN_USERNAME` | 是 | 初始管理员用户名，默认 `admin` |
| `ADMIN_PATH` | 否 | 后台页面/API 路径，默认 `<admin-path>`；不能用 `admin` |
| `ADMIN_PASSWORD` | 是 | 初始管理员密码，至少 8 位 |
| `SECRET_KEY` | 是 | session cookie 签名密钥，重启后旧登录失效 |
| `REVIEWER_USERNAME` | 否 | 初始审核员用户名 |
| `REVIEWER_PASSWORD` | 否 | 初始审核员密码 |
| `ADMIN_TOKEN` | 否 | 兼容旧部署的 Bearer token（拥有管理员权限） |
| `COOKIE_SECURE` | 建议 | HTTPS 下设 `1` |
| `TRUST_PROXY` | 反代后设 `1` | 从 `X-Forwarded-For` 取真实 IP |
| `RATE_LIMIT_PER_HOUR` | 否 | 每 IP 每小时最多提交数，默认 8 |
| `DATA_DIR` | 否 | 默认 `/data`（Docker） |
| `CATALOG_PATH` | 否 | 默认 `$DATA_DIR/catalog.csv` |
| `CATALOG_SEED_PATH` | 否 | 启动时如果目录不存在，从该路径复制初始 CSV |

## Windows 升级包（以后用这个）

以后发布新版本时，会提供：

```text
freedeck-submit-web-upgrade-1.0.2.zip
```

升级步骤：

1. 把升级包解压到任意位置（不用覆盖安装目录）
2. 双击 `upgrade.bat`
3. 脚本自动：
   - 从 `C:\ProgramData\freedeckCY\install_path.txt` 找安装目录
   - 停止 `FreedeckSubmitWeb` 计划任务
   - 备份 `data/`、`.env`、旧代码到 `backups/upgrade-时间/`
   - 安装新依赖
   - 替换代码，保留 `data/` 和 `.env`
   - 重启任务
   - 检查 `/api/health`
   - 健康检查失败自动回滚代码并重启旧版本

如果找不到安装标记（旧版本安装），会提示输入安装目录，例如：

```text
D:\freedeck-submit-web
```

升级包不含 `data/`、`.env`、`seed/`，不会覆盖玩家提交和目录。

维护者生成升级包：

```bash
python build_upgrade.py
```

## 升级版本

### Docker

```bash
cd freedeck-submit-web
docker compose down
tar czf /root/freedeck-submit-backup-$(date +%F).tar.gz data .env

# 解压新版本覆盖代码，保留 data/ 和 .env
unzip -o /path/freedeck-submit-web.zip
# 如果 zip 解压到 freedeck-submit-web/ 子目录，只覆盖代码文件
docker compose up -d --build
```

`seed/catalog.csv` 只在 `data/catalog.csv` 不存在时使用，不会覆盖服务器现有目录。

### Windows 小皮 / NSSM

```cmd
nssm stop FreedeckSubmit
```

备份：

```cmd
xcopy data D:\backup\freedeck-submit-data /E /I
copy .env D:\backup\freedeck-submit.env
```

解压新版本覆盖项目文件，**保留 `data` 和 `.env`**，然后：

```cmd
nssm start FreedeckSubmit
```

### 升级后检查

```text
https://你的域名/api/health
https://你的域名/api/catalog/meta
```

后台 `/<admin-path>` 确认目录行数、账号和待审核记录仍在。

## 手工测试

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
DATA_DIR=./data uvicorn app:app --port 8080
```

公开提交：

```bash
curl -X POST http://127.0.0.1:8080/api/submit \
  -H 'Content-Type: application/json' \
  -d '{"name":"测试游戏","platform":"pc","share_url":"https://cloud.189.cn/t/abc123","openpath":"Game/Game.7z"}'
```

管理员 API（Bearer token）：

```bash
# 先登录拿 cookie，再调用；也支持 ADMIN_TOKEN Bearer
curl -c /tmp/cookies -X POST http://127.0.0.1:8080/api/<admin-path>/login \
  -H 'Content-Type: application/json' \
  -d '{"username":"admin","password":"你的密码"}'
curl -b /tmp/cookies http://127.0.0.1:8080/api/<admin-path>/submissions?status=pending
```

## 安全说明

完整审计见 [SECURITY_AUDIT.md](SECURITY_AUDIT.md)。生产部署务必加 HTTPS 反向代理，并设置 `COOKIE_SECURE=1`、固定 `SECRET_KEY`、`TRUSTED_HOSTS`；具体剩余风险与依赖说明见审计文档。

- 管理后台为账号密码登录，密码使用 PBKDF2-SHA256 哈希；请开启 HTTPS
- 审核员只能审核，不能上传目录或管理账号
- 所有写接口检查同源 Origin
- 公开提交有每 IP 限流和蜜罐字段
- 不接受账号、Cookie、游戏文件上传
- 单条提交 64KB 限制，目录上传 64MB 限制
- 插件只读 `catalog.csv`，不会把玩家提交直接写入本地
