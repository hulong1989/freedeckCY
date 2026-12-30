## v0.58.39

**FreedeckCY 修复百度登录成功后点检查/使用被报「HTTP405 限流」：实为请求头触发百度 WAF，不是频率限制。**

- **实测根因**：同一出口 IP 请求 `pan.baidu.com/rest/2.0/xpan/nas?method=uinfo`：仅 `User-Agent + Cookie`（或再加 `Accept`/`X-Requested-With`）→ HTTP 400 JSON（到达业务层）；一旦带 **`Referer`、`Origin` 或 `Accept-Language`** → 405 HTML，且之后约 30–60 秒内同 IP 所有 pan 请求都 405（冷却后最小请求恢复 400）。0.58.38 的 `check_baidu_web_health` 与下载/分享/列表等 pan 请求仍带这些头，于是刚登录成功也被判成「限流」。
- **修复**：`baidu_client` 新增 pan 请求头 denylist + `_pan_min_headers()`；所有 pan/网盘业务请求（health、verify、share verify/list、resolve、transfer、filemetas、dlink、delete、home 等）统一最小安全头（UA + Cookie + 必要 Content-Type/Accept），**移除 Referer / Origin / Accept-Language**；urllib 回退同样过滤。`baidu_qr` 的 `_pan_api_headers`/`_auth_hop_headers`/`_pan_home_headers` 同步清理；**passport 扫码 getqrcode/poll/qrbdusslogin 头保持不变**（扫码确认修复不回退）。405 冷却保留作兜底。
- **真机确认**：Deck 0.58.38 百度已登录（账号 同福山庄；BDUSS/STOKEN/PTOKEN 等 10 项 Cookie 完整），health 仍 405；最小头 fake-cookie 测试返回 HTTP 400 errno=-6（正常业务），不再 405。更新后重新加载插件即可（模块级 90s 冷却随之清掉）。
- **测试**：全量 **5208 passed / 4 skipped**；新增 pan 请求头断言（health/share/verify/transfer/filemetas/dlink/delete 等）与 passport QR 头未误改断言。Windows 0.12.44 同步（helper 重建）。
## v0.58.38

**FreedeckCY 修复百度扫码确认后一直停在「已扫码，请在手机上确认」并过期（0.58.37 实测）。**

- **根因**：百度确认票据 `v` 有效期约 2 秒，而扫码后前端每 **5 秒**才轮询一次（检测到 scanned 还会重置为 5s），常常错过票据；同时解析遇到 `status=1` 会直接判 scanned，即使响应带了 `v` 也丢弃。另 poll 响应 Cookie 未回传给换票、getqrcode/poll 的 Referer 用的是 passport（现网 netdisk 流程参考实现用 `https://pan.baidu.com/`）、长轮询只有 8s。
- **修复**：扫码后 **500ms 快速轮询**（waiting 1000ms），按 seq 做 in-flight 守卫不并发排队；只要响应带非空 `v` 就按 confirmed（包括 `status=1+v`）；poll Set-Cookie 写入共享 cookie dict 并供后续 `complete_login` 使用；getqrcode/poll/qrbdusslogin 统一 `Referer: https://pan.baidu.com/`；后端长轮询 8s→20s。`status=1` 无 v 仍为 scanned，`status=2` 仍过期。
- **Windows 0.12.43**：helper `_baidu_poll_timeout` 默认 20s；`status=1+v` 经最新 baidu_qr 归 confirmed；同一 cookies dict 经 poll 更新后用于 complete_login；扫描后连续轮询无 5s 等待；无 UI 改动。
- **测试**：全量 **5205 passed / 4 skipped**；UI harness QR 243 / Baidu 321；新增 poll→confirm 时序、status=1+v、共享 Cookie、Referer、20s 超时、500ms 轮询/无并发队列测试。
## v0.58.37

**FreedeckCY 修复 Deck/SteamOS 精简 Python 缺少 `xml.etree` 时夸克/迅雷二维码生成失败。**

- **根因**：二维码 SVG 生成依赖 `qrcode.image.svg` → `xml.etree.ElementTree`。SteamOS/Decky 的精简 Python 没有 `xml.etree`，0.58.35 在夸克启动阶段直接抛 `ModuleNotFoundError: No module named 'xml.etree'`（用户报「获取夸克二维码失败：二维码组件不可用」）；迅雷同理。0.58.36 的 PNG 兜底虽已生效，但仍先尝试 SVG 并可能把旧错误带出。
- **修复**：`_build_qr_images` 改为 **PNG 优先**（纯 qrcode 矩阵 + zlib/struct，完全不需要 xml.etree / Pillow / lxml），SVG 仅作可选附加字段，失败静默忽略；PNG 成功绝不因 SVG/XML 缺失失败或报警。夸克/迅雷二维码现在始终返回 PNG `qr_data_url`；QAM 优先显示 PNG。
- **Windows 0.12.42 同步**：helper 去掉模块级 `qrcode.image.svg` 导入（改为二维码生成时才导入）；夸克/迅雷 `qr_ready` 先做 PNG，SVG 失败不再整体失败；`image_base64` 仍优先渲染。
- **测试**：新增「xml.etree 缺失时 `_build_qr_images` 仍返回 PNG」回归；全量 pytest 5199 passed / 4 skipped；helper 51 项；Node 119 项。
- **使用提示**：插件更新后请重启 Steam/Decky 或重载插件，确保旧后端进程退出；若仍看到旧版「二维码组件不可用」报错，说明仍在运行 0.58.35 的后端。
## v0.58.36

**FreedeckCY 修复 0.58.35 实测回归：百度/夸克扫码确认后仍失败、百度 HTTP405 限流、Windows 百度二维码内容错误。**

- **百度 HTTP405 根因**：扫码确认后 `complete_login` 连续做 uinfo→gettemplatevariable→list 验活，成功回调又自动做 health，短时间内多次打 `pan.baidu.com` → 被 WAF 限流（实测所有 pan 路径持续返回 405）→ 把新登录误判失败并吞掉凭据。现改为：**换到 BDUSS + 网盘 STOKEN 即保存成功**，默认不做阻塞验活；有 `stokenList` 的 `netdisk#` 时直接用并跳过 auth hop；只有缺 BDUSS/STOKEN 才失败。405 记 **90s 冷却**，冷却期内 health/verify 直接返回 `stage:"unavailable", transient:true`「百度接口暂时限流（HTTP405），登录态已保留，请稍后重试」；`check_baidu_web_health` 默认只打一次 uinfo，避免再触发限流。
- **百度二维码本地兜底**：`request_qr()` 返回真实 `qr_content`（`wappass.baidu.com/wp/?qrlogin&t=…&sign=…&cmd=login&lp=pc&adapter=3&tpl=netdisk…`）；`fetch_qr_image` 远端失败/返回 HTML 时自动用 vendored qrcode + 纯 Python PNG 本地生成（`qr_data_url`）。不再把图片 URL 当二维码内容。
- **凭据严格性**：百度默认路径不再把 passport `pp#` STOKEN 落盘（只接受 `netdisk#` 或 auth hop 得到的 pan STOKEN；auth hop 405/冷却时不保存错误值）；Quark `account/info` 必须是非空 JSON 且明确成功（空 body/HTML/缺成功标记失败）；Xunlei 非瞬态 refresh 失败归 `login_invalid` 提示重新扫码。
- **夸克**：扫码确认后的 `_verify_quark_capability`（/config→/file/sort）从阻塞步骤改为默认跳过（仅 env 诊断），成功只要求 `account/info` 成功 + login_method + drive-pc flush + 非空 `__puus`；缺失 `__puus` 只重试一次 flush；整体 18s 预算。health 405/5xx/429/HTML/网络 → `unavailable` + 登录态保留 + 30s 冷却，401/403 仍判断失效。
- **迅雷**：health 同等 405/5xx/429/HTML→`unavailable` 冷却；refresh 瞬态错误且旧 token 失效 → `unavailable` 不再误报 `login_invalid`。
- **PNG 二维码兜底**：夸克/迅雷 snapshot 同时返回 `qr_data_url`（纯 Python PNG）与旧 `qr_svg`，QAM 优先 PNG（规避部分环境 SVG data URI 不显示）；Baidu 支持 qr_data_url（含本地兜底）、qr_svg 兜底。
- **UI**：移除百度/夸克/迅雷扫码成功后的自动 health 请求（只在手动点「检查登录状态/检查登录」时调用）；`unavailable`/405/限流显示黄色「登录态已保存；接口暂时限流，请稍后重试」，不再红字判失败；已登录状态/账号保持。Tianyi 自动只读 health 保留。
- **Windows 0.12.41**：修复百度 helper 把 `imgurl` 编 QR 的 P0（改用真实 `qr_content`/PNG；Electron 改 imageBase64 优先）；夸克 helper 同步非阻塞+flush 重试+PNG；同步 quark_client 405 冷却/unavailable。
- **测试**：全量 **5198 passed / 4 skipped**；UI harness QR 243 / Baidu 304 / bridge 50；Windows Node 13 套件 119 项、helper 51 项。真实手机扫码/下载仍待验证；如仍遇百度 405，请等待数分钟后再试（临时 WAF 冷却）。
## v0.58.35

**FreedeckCY 天翼 / 百度 / 夸克 / 迅雷 四种网盘登录彻底修复；天翼改为 QAM 原生扫码。**

- **天翼（根因：旧 appId）**：旧 `loginUrl.action?pageId=1` 落到 legacy `appId=cloud`，扫码会话与现网官方 PC 不一致 → 永不成功。现切 `unifyLoginForPC.action` → 官方 **appId 9317140619 / 7.2.4.0**、`clientType=10020`（登录入口）/`1`（QR 轮询）、`cb_SaveName=3`、`isOauth2=false`、`state=""`、`paramId`、`REQID/lt/Referer` + 持久化 **`user-finger`**；二维码用 `getUUID.uuid`（完整 qrClinentLogin URL，`image.do` 图片经解码校验一致），全程有状态 CookieJar。
- **天翼成功换票**：状态 0 后 `getSessionForPC.action`（带 appId + TELEPC/7.2.4.0/web_cloud.189.cn，失败按 OpenList 不带 appId 再试）→ `ssoLogin.action`（不跟随 302 读 `COOKIE_LOGIN_USER`）→ `getUserBriefInfo` + portal 回退校验，通过才落盘；最终仍走现有 Cookie 下载链路；换不到有效 Cookie 不再假成功。`get_user_account/check_login_state` 区分明确失效与瞬态：portal 超时/5xx 保留本地登录；finalize 20s / start 30s 总预算；verify 瞬态重试。
- **百度**：`stokenList` 解析（`netdisk#` 网盘域 STOKEN 优先，区别于 `pp#` passport）；`complete_login` 候选逐个验活（uinfo + gettemplatevariable + 带 bdstoken 的 list 补充探针），验证不过不写 store；`request_qr/poll_qr` 补 `gid`/`callback`/`logPage`；轮询 4xx/5xx/HTML/超时/未知 errno 前 4 次保持等待（5 次失败），`errno=50000` 风控直接失败；`fetch_qr_image` 拒绝 WAF HTML；health 分类 risk/restricted/login_invalid/stoken_invalid。
- **夸克**：`_http_json_once` 合并 302 history 的 Set-Cookie（`__puus` 轮换不再丢）；扫码换票 7 步 + drive-pc `/config`→`/file/sort` 能力回退；`__puus` 空值拒绝；5xx/408/429/超时/200 非 JSON 保持 waiting（5 次上限）。
- **迅雷**：**保留真扫验证过的旧 `XW5SkOhLDjnOZP7J` + v3 `qrlogin?redirect_uri=` 包装**（实测新 NAS client 的裸 verification URL 404，不作为主路径；仅保留常量）；支持 `verification_url_qrcode` 优先；refresh 5xx/429/网络归 transient 不误判登录失效；QR 成功清旧 Cookie；轮询瞬时错误 5 次上限。
- **登录 UI**：**天翼账号区改为 QAM 原生 QrLoginPanel**（新增 RPC `start_tianyi_qr_login/poll_tianyi_qr_login/stop_tianyi_qr_login/get_tianyi_qr_login_image/check_tianyi_login_health`；stage 归一 running→waiting、await_confirm→scanned；图片 base64 不走本地端口；保留桥接页备用；主面板登录也走原生扫码）。百度/夸克/迅雷扫码成功自动健康校验并展示；health generation/epoch 保护防注销/重扫竞态；QrLoginPanel 卸载取消活跃 session；过期/重试/图片失败/取消竞态补测。i18n 15+ 新词条。
- **测试**：全量 **5126 passed / 4 skipped**；UI harness QR **231 checks** / Baidu **202** / bridge 50；`tsc --noEmit` 0；ruff pass。新增 `test_tianyi_qr_login_new_appid.py`(17)、`test_tianyi_qr_login_rpc.py` 等。
- **未验证**：真实手机扫码成功路径（无账号/手机；基于最新开源真扫实现与现网接口探测）、Steam Deck 真机（离线）、Windows 真机；天翼 getSessionForPC/ssoLogin 成功 302 为真机前最高风险点。
## v0.58.34

**FreedeckCY 游戏库「自动换」：不用点「换一批」，停留时每 15 秒自动轮换。**

- 默认随机发现页自动轮换：每 15 秒换一次 seed，Hero、分类货架、最近更新 shelf 和当前游戏列表一起换新；不再显示手动「换一批」按钮（点击当前「随机发现」排序 chip 仍可立即换）。
- 自动暂停避免打断：加载中、搜索/筛选面板展开、批量模式、安装/健康检查处理中、游戏详情打开时暂停；翻到第 2 页之后暂停；向下滚动浏览（scrollTop > 96）时跳过，回到顶部/关闭详情后继续；页面隐藏时不触发。
- 搜索栏显示「每 15 秒自动换一批」提示（仅自动轮换生效时）；打开/刷新目录/清空筛选仍立即换 seed；同一 seed 的「加载更多」不重不漏。
- 新增 `LIBRARY_DISCOVER_AUTO_ROTATE_MS = 15000`；`libraryDetailOpenRef` 跟踪详情弹窗暂停；自动定时器含 cleanup、隐藏页/滚动/详情跳过。
- 测试：`test_ui_auto_rotates_discover_on_timer_without_manual_button` 等；全量 **4999 passed / 4 skipped**（node 在 PATH）；`tsc --noEmit` 0。

## v0.58.33

**FreedeckCY 游戏库「随机发现」：每次打开/换一批看到不同的游戏，不再总是目录前 30 个。**

- 默认排序改为 **随机发现**（`sort=discover`）：每次打开游戏库生成随机 seed，后端 `GameCatalog.list` 用 `blake2b(seed:game_id)` 稳定排序；同一 seed 的「加载更多」不重不漏，换 seed 即换一批；显式「默认排序 / 名称 / 大小」保持确定性。
- 搜索栏新增 **换一批**（随机发现时显示）；「刷新」远程目录与「清空筛选」也会换新 seed；退出重进游戏库自动换一批；Hero 推荐文案随随机发现显示「推荐 · 随机发现」。
- **最近更新 shelf 同步轮换**：`get_tianyi_catalog_update(max_items=50)` 取更多新增，按同一 seed 轮换显示 12 条（不足 12 条保持原样），不再每次都是同 12 个。
- 随机发现不参与「已筛选」判断，默认仍显示 Hero / 最近更新 / 分类货架；分类货架与 Hero 随当前随机页变化。
- 后端：`GameCatalog.list(seed=...)`、`catalog_flow.list_catalog(seed=...)`、RPC/HTTP `seed` 透传；缺省 seed 自动生成并随响应回传供续页。
- 测试：新增 `tests/test_library_discover.py`（8）与 `test_library_prefs.py` 服务层 seed 透传（1）；全量 **4998 passed / 4 skipped**；`tsc --noEmit` 0。

## v0.58.32

**FreedeckCY 网盘扫码登录 + 下载全链路修复**（天翼 / 百度 / 夸克 / 迅雷；Windows 0.12.38 配套 helper 重建）。

- **夸克扫码登录不再假成功**：成功换票补全 `account/info → user_login_method_info → drive-pc auth/pc/flush → config`，合并全夸克域 Cookie 并强制要求 `__puus`；无效 ticket 的 HTTP200+`success:false`+ctoken 不再被当成功保存。`50004003` 按「已扫码待确认」保持轮询，网络/5xx 轮询保活。
- **夸克下载**：分享解析 BFS 递归展开文件夹（保留 folder + 全部后代叶子，带 `path`/`folder_path`/`depth`；`902a4e4d4e2d` 可展开 Sakura Wars/10 分卷、`0abcf79ad933` → Dinghai/3 文件）；UA 改官方 PC 客户端 UA（大文件 23018）；save host 优先 drive-pc；Cookie 轮换（`__puus` 等）在解析/取链/重试后写回 store，重试换链用最新 Cookie。
- **迅雷**：接入 refresh_token 刷新（`refresh_xunlei_access_token`，轮换 refresh/expires_at；过期/401 自动刷新一次）；登录后转存取链（同号直查 / 异号 share/restore→tasks→files?usage=CONSUME，压缩包无链改名重试）；resolve 记录 sharer_id/ancestor_ids；QR slow_down 5s 退避、expires_at 持久化；健康检查先刷新再探测。
- **百度扫码解析 P0**：现网 `qrbdusslogin` 的 `data` 为单引号键（非严格 JSON），原解析直接失败/丢真实错误；新增无 eval 的 JS 字面量转换器，正确解析 `session`/`user` 与错误提示。`complete_login` 区分 pan 域 Cookie、走 passport auth hop 取 pan STOKEN、采用登录响应新 BAIDUID、urllib 回退真正带 QR Cookie；扫码后第一次 poll 不再冲掉 `qr_data_url` 导致二维码消失。
- **百度下载**：bdstoken 首页兜底改 `/disk/main`→`/disk/home`（旧 `/disk/home` 302→405）；transfer/filemetas 登录失效/安全验证给出可操作提示；重试补传 `file_name`，旧任务回退持久化 `baidu_transfer_path`；BDUSS 判定统一按 Cookie 名 `startswith("BDUSS")`（`BDUSS_BFESS` 有效、`XBDUSS` 不误判）。
- **天翼文件夹分享（全量 194 条 PS3 等）**：`_parse_files` 同时解析 `fileListAO.folderList`，保留 folder 条目并 BFS 递归展开叶子（`name` 基名、`path` 相对路径、`folder_path`；根/子目录 60/页分页；target 命中目录只展开该子树、命中叶子提前停）；PS3 `openpath=CH097` 现返回 186 项（180 folder + 6 分卷），无 target 的 722 文件分享不再只返回 60。纯 Python fallback 文件夹根改用 `rootFileId`（旧 shareId → 400 FileNotFound）并递归；Node fallback 同步 folderList/递归/target。提取码缺失/错误给明确提示；`InvalidSessionKey`/`invalid accessToken`/HTTP200 业务错误归为登录失效。
- **扫码 UI 状态机**：Quark/Xunlei `QrLoginPanel` 的 waiting/scanned 都继续轮询，单次 poll 失败 3 次才失败，poll 超时 15s→30s，按会话序号隔离 in-flight poll/start/cancel，修复双击/取消/旧响应回填，成功显示 account；百度扫码 waiting/scanned 合并保留二维码，失败时提供可点二维码链接；天翼登录桥接页 `visibilitychange hidden` 只暂停轮询不再 `stopQrSession`（切窗口/Steam overlay 不再杀二维码），改串行轮询防并发堆积；天翼账号页未登录新增「扫码登录天翼云盘」入口（`get_tianyi_login_url` → 外链桥接页），登录返回自动刷新状态；QR 图片按 PNG/JPEG/GIF/WebP 魔数纠正 MIME（原 PNG 被标 image/jpeg）。
- **下载调度**：新增 `download_selection.py` 统一文件夹分享选择（PS3 `openpath=CH097` 按目录前缀收集后代、PC 无 openpath 取全部叶子、Quark 仅无叶子时 walker 兜底）；plan/tasks 保留相对子目录路径与 `out`，重复 basename 不再冲突；旧同名安装包/`.aria2` 先隔离备份，避免 aria2 `continue=true` 误把旧文件当已下载；直链 400/401/403/errorCode 22/24 自动换链一次（`_readd_task_download`），换链前用 `changeOption` 刷新 Cookie/UA/Referer；aria2 header 去 CR/LF、空 Cookie 不发送、拒绝非 http(s) 直链；`retry_task` 失败不清已有进度；安装失败/放弃重试 best-effort 清理百度/夸克临时转存；`prepare_install`/`start_install` RPC 返回的 plan 脱敏（`share_ctx` 去 `_authorization`/`_cookie`/`_credentials_updated`/refresh_token/access_token）。
- **安全/边界**：之前 `prepare_install` 把 `_authorization`/`_cookie` 原样返回给前端 RPC，现已脱敏；Baidu/Quark/Xunlei cancel 与在途 poll 竞态按 generation 隔离，取消后不再写 store；`clear_baidu_login` 清 QR session；天翼 `NEED_EXTRA_VERIFY` 终态关闭 QR 上下文。
- **Windows 0.12.37 云盘 helper P0 修复**：`action=login` 的 `globals()["emit"]=redacting_emit` + `redacting_emit` 内 `emit(data)` 自递归 → 天翼扫码必报 `maximum recursion depth exceeded`，连 starting 都发不出；已修 emitter 注入并补天翼 QR 全流程 mock 测试。`cloud-helper` 需重建才能随客户端生效（详见 Windows CHANGELOG / docs/CLOUD_HELPER_REBUILD.md）；旧 helper 下 Electron 会对 tianyi recursion 自动降级为网页登录。Windows 同时修：管道 stdout UTF-8 跨 chunk 中文字符串（StringDecoder）、cloud-auth cookie 恢复按自身域生成 URL（修 0.12.37 sessionData 迁移后 passport.baidu.com/open.e.189.cn 子域 Cookie 被拒）、百度 Cookie header 去重 STOKEN、天翼/百度 helper download 的 target_name/UA/Referer。
- **独立复审后补强**：迅雷 refresh_token 与手动凭据/登出绑定（save/clear 清 refresh；重试/健康检查刷新前快照，旧结果不覆盖新凭据、不复活登出账号；任务不再持久化 refresh_token）；迅雷 restore/task 响应 `params` 为 JSON 字符串也能解析 `trace_file_ids`；RPC plan 改为严格白名单（`bdstoken/stoken/pass_code_token/randsk/sekey/refresh_token/access_token/...` 均不出前端）；旧文件隔离失败时回滚恢复；`file_id` 回退名/相对路径清洗 + `local_path` 越界断言；分享截断写入 `plan.warnings`；天翼 prepare/start 超时 30s → 90s/120s（超时后刷新任务），百度 QR poll 45s → 70s；百度 JS 字面量解析改平衡括号匹配（跳过前缀数组）。
- **测试**：全量 pytest **4983 passed / 10 skipped**；新增 UI harness：二维码登录 129 checks、百度 QR 104、天翼桥接页 50；`tsc --noEmit` 0，`ruff check .` 通过；Windows Node **12/12 套件 106/106**，helper Python 5/5。
- **未做/边界**：真实账号扫码/换票/转存/大文件下载与 Steam Deck 真机未验证（Deck 离线）；Windows 真机 helper 重建后仍需冒烟；PS3 若解压为 `PS3_GAME/USRDIR/EBOOT.BIN` 文件夹格式，`emulator_manager.find_rom_file` 仅认 .iso/.pkg/.elf/.self（存量缺口，未改）。

## v0.58.31

- **FreedeckCY 备份恢复路径失效修复（R1）**：生成恢复计划后编辑「备份包路径」原先只更新输入框，旧计划仍可执行、两次确认后后端才报「计划与参数不一致」；现在路径变更即清空 `backupPlan`、检查结果、错误与结果，提示「已修改备份包路径，请重新生成恢复计划。」并禁用「执行恢复…」，必须按新路径重新生成计划（同值回调不误清、恢复忙碌时忽略、无计划时不显示误导提示）。新增 backup harness 场景（411→466 checks）与静态契约。
- **Mod 区旧响应回填修复（R4）**：`GameModSection` 的 Mod 列表 / 加载器 / 依赖 / 游戏更新 / 加载器备份 / 原生 Mod / 配置文件 / 自动更新检查统一 `isCurrentModSectionRequest` 守卫（各自请求序号 + 挂载 + 当前游戏 + 当前安装态）；切游戏、卸载、卸载后重装、刷新、卸载组件后的迟到响应（数据或错误）一律丢弃，不再 setState；游戏 / 安装态变化先作废旧请求并清空旧状态，再发新请求（effect 声明顺序已固定）。新增 3 个乱序响应 harness 场景（364→575 checks，含卸载后 `stateUpdatesAfterUnmount` 计数）与静态契约。
- **弹窗关闭体验补齐（R5）**：抽出 `useFdcModalEscape(rootRef, onClose)`（优先 `ownerDocument`、无 DOM 退回 `window`、输入框 / textarea / select / contentEditable 内不拦截、挂载 / 卸载时注册 / 注销并 cleanup；叠加弹窗只关最上层，宿主 `FdcConfirmModal` 挂载时阻挡底层关闭避免连关 / 丢编辑）；Steam 工坊与 Thunderstore / GameBanana / Nexus 市场、安装确认、Mod 配置编辑器、共享配置分享 / 预览、SaveVault 恢复计划、云存档冲突选择统一复用（忙碌状态传 `undefined` 不关闭）。`ModConfigEditorModal` 标题行末尾新增首屏可见「关闭」按钮（`marginLeft:auto`，根容器顶部 44px 安全区避开 Steam 顶栏），保留底部关闭，并复用 `closeModal` 的 `busyRef` 忙碌保护。新增编辑器关闭（+39 checks）与叠加 Escape（+14 checks）harness 场景，更新 modal dismiss 静态契约（14→26 条）。
- **Steam 工坊错误 / 状态文案英文（R3）**：本地超时 / 兜底 / AppID 校验 / 保存清除状态文案经白名单 `steamWorkshopUiText()` 在英文模式补翻译；后端动态中文错误（`status.error`、非空 `listing.message`、详情警告等）保持原样不硬翻，节点仍保留 `data-fdc-i18n-skip`。i18n harness（42→60 checks）+ 新增工坊英文 harness 场景（+49 checks）+ 静态契约。
- **同步 Web 1.85.2（待部署）`missing_pwd` 健康状态**：`catalog_health_client.HEALTH_STATUSES` 加入 `missing_pwd`（不再被旧白名单丢弃）；详情健康标签显式映射为「缺少提取码」（红色风险源，非健康），自动选源会跳过它改选健康源，未知状态仍兜底「未检测」；en 词条 `Missing passcode`。新增后端白名单 / 归一化测试、UI 静态契约、link_health harness 场景（280→303 checks）。
- 未修：R2（i18n `originalText` WeakMap 在 en→zh 后回灌旧原文）——需真实 DOM / MutationObserver 环境验证，属存量 v0.28 逻辑、风险中高，本轮不动，留待后续带 jsdom 的专项修复。
- 测试：全量 pytest **4789 passed / 10 skipped**（Python 3.12.14；基线 4768 + 21）；`tsc --noEmit` 0；重建 `dist/index.js` 并重打 x86_64 / arm64 zip。

## v0.58.30

- **FreedeckCY 审计修复（i18n）**：英文模式备份恢复第一次确认框不再出现「目标File已存在」「Target Folder已有 2同名File」等中英混排；新增整句数字模板翻译与 en 词典词条。
- **Steam 工坊列表补标题**：搜索结果行此前从未渲染 Mod 标题（仅详情显示）；现结果行顶部显示 title，便于辨认/点选。
- **Steam 工坊请求竞态**：新搜索/翻页会失效在飞旧详情（避免旧详情回填与「正在加载详情...」残留）；清除 Key 时同时失效在飞列表/详情；补充 stale response harness 场景。
- **底部手柄提示 i18n**：0.58.29 新增的 `onCancelActionDescription` 等 FooterLegend 文案在英文模式保持中文；12 处改走 `fdcUiText`，新增静态测试。
- 测试：新增/更新 i18n（31→42 checks）、mod_config harness（336→364 checks）与静态契约；Python 3.12/3.14 均 **4768 passed / 10 skipped**。

## v0.58.29

- **FreedeckCY Steam 工坊弹窗无法关闭修复**：`SteamWorkshopModal` 根 Focusable 补 `onCancel: onClose` / `onCancelActionDescription: "关闭"`，B / 返回可关；header 行末尾新增始终首屏可见的「关闭」按钮（`marginLeft:auto`，保留底部关闭）；根容器顶部留 44px 避开 Steam 40px 顶栏，确保 header 与顶部关闭按钮首屏可见；新增 window `keydown` Escape 兜底（useEffect cleanup，INPUT / TEXTAREA / SELECT / contentEditable 内不拦截，避免影响 TextField 输入）。
- **其它独立市场 / 配置弹窗补 `onCancel`**：Thunderstore 安装确认、Thunderstore / GameBanana / Nexus 市场、Mod 配置编辑器、共享配置分享 / 预览、SaveVault 恢复计划、云存档冲突选择弹窗的根 Focusable 均补 `onCancel`（忙碌时沿用原按钮禁用语义；Mod 配置编辑器复用 `closeModal` 的 busy 保护），B / 返回可关。
- 新增 `tests/test_modal_dismiss_ui.py`（13 条静态契约）与 `tests/ui/mod_config_harness.cjs` 的 Steam 工坊关闭场景（+24 checks，共 336）；覆盖顶部关闭 / Escape 兜底 / cleanup / 其它市场 onCancel。
- Steam Deck 真机验证：0.58.29 上「Steam 工坊」打开后首屏可见顶部关闭并关闭、Escape / onCancel 可关；0.58.28 的 eyebrow、中文确认弹窗与未安装 Mod 区修复复测无回归。
- Python 3.12.14 与 3.14.11 全量 pytest 均为 **4767 passed / 10 skipped**；重编 `dist/index.js`，重打 x86_64 / arm64 发布包。

## v0.58.28

- **详情页 eyebrow 品牌大小写修复**：`.fdc-detail-eyebrow` 的 `text-transform: uppercase` 会把「FreedeckCY 游戏库」显示为「FREEDECKCY 游戏库」；移除 uppercase 并将字距 1.4px 调为 0.6px，恢复品牌大小写。
- **中文模式确认弹窗 i18n 修复**：`translateString()` 增加语言门控（仅 `en` 模式查词典，其余语言原样返回），修复中文模式下 ConfirmModal / showModal 的标题、说明、按钮被翻成英文或中英混排（如备份恢复「确认执行备份恢复？」弹窗：标题/说明/取消是英文、继续是中文）；英文模式行为不变。
- **未安装游戏 Mod 区提示修复**：未安装时不再请求 Mod 列表 / Mod 配置文件（不再显示红色「读取 Mod 列表失败：游戏未安装…」+ 重试，也不显示「还没有 Mod」空态），只显示友好提示并隐藏「展开 Mod 配置文件」；安装后自动重新请求。保留已安装状态的列表/编辑/错误重试逻辑。
- 新增 `tests/ui/i18n_language_harness.cjs`（31 checks）与未安装 Mod 区 harness 场景（25 checks）及静态契约测试。
- 文档同步 Web **1.84.0**（内置链接健康 checker / 服务端链接健康定时检查）；Python 3.12.14 与 3.14.11 全量 pytest 均为 **4754 passed / 10 skipped**（较 0.58.27 +3 条）；重编 `dist/index.js`，重打 x86_64 / arm64 发布包。
- **Steam Deck 真机回归（0.58.27 → 0.58.28）**：SteamOS 3.9.8 / Decky Loader 4.0.0 上复核游戏库、搜索、详情页、链接健康标签、设置 8 个 tab、备份与迁移与 Mod 区提示；0.58.28 实机确认 eyebrow 正常大小写、确认弹窗中文完整。

## v0.58.27

- **用户可见品牌统一为 `FreedeckCY`**：QAM 标题/设置与游戏库页面标题、全部 toast 与面板标题、Web 游戏库与登录桥接页、诊断包标题、`plugin.json` / `package.json` 描述、README / docs / CHANGELOG 中的展示品牌统一写作 `FreedeckCY`；`plugin.json` 的 `name`、`src/index.tsx` 的 `manifest.name`、`definePlugin` 返回的 `name` 与自更新 `utilities/install_plugin` 的 name 参数同步改为 `FreedeckCY`（`author` / `tags` / `image` 未改）。
- **技术标识保持不变**：仓库名/URL `hulong1989/freedeckCY`、`FREEDECKCY_*` / `FREEDECK_*` 环境变量、Python 模块与函数、`~/.local/share/freedeckCY` 等数据目录、`freedeckCYCloudSaves` 云存档根、备份格式 `APP_NAME="freedeckCY"`、`freedeckCY` UA / 协议键 / 启动 token、`/freedeckcy/*` 路由、`freedeckcy.*` localStorage key、zip 顶层目录 `freedeckCY/`、发布包名 `freedeckCY-v*.zip`、插件目录名 `freedeckCY`、脚本/测试文件名均未改。
- **Decky Loader 身份与一次性升级注意**：Decky Loader 以 `plugin.json` 的 `name` 作为插件 key，`plugin_directory` 仍为 `freedeckCY`，既有设置/数据目录不变。**从 ≤v0.58.26 升级**：旧版内置「安装更新」仍以旧 name `freedeckCY` 调用 `utilities/install_plugin`，Decky 解压新包后会因找不到同名插件而中断（旧插件已卸载、新文件已落盘）；请**重启/重载 Decky Loader**，或直接用「开发者 → 从文件安装插件」安装 v0.58.27 zip 后重启一次。v0.58.27 起自更新已传入新 name，后续升级不受影响。
- 新增 `tests/test_brand_display_name.py` 品牌一致性测试（8 条：identity 四处一致、插件目录/zip 顶层仍 `freedeckCY`、数据路径/环境变量/UA/路由/localStorage 保留、无技术标识误大写、CHANGELOG/README 升级说明）；同步更新旧品牌断言与 Decky 4 兼容 harness。
- Python 3.12.14 与 3.14.11 全量 pytest 均为 **4751 passed / 10 skipped**；重编 `dist/index.js`。

## v0.58.26

- **Decky Loader 4.0 / 新版 Steam ESModule 客户端适配**：前端依赖升级 `@decky/ui 5.0.4`、`@decky/api 1.2.0`；loader API 仍连接 v2（同时兼容 Decky 3.3.1 与 4.0.0）；18 个 `DFL.*` 导出/嵌套成员静态审计；补齐 `staticClasses` / `gamepadTabbedPageClasses` 缺失或空映射时安全降级与标题 fallback；重编 `dist/index.js`。
- **SteamOS 3.9.8 / Python 3.14 兼容**：Decky 4.0.0 自带 Python 3.14.8；Python 3.14.11 与 3.12.14 均 **4743 passed / 10 skipped**；修复 `asyncio.iscoroutinefunction`、aiohttp 3.14 路由 bare function 与 AppKey 告警；CI 增加 3.12 + 3.14 矩阵。
- **Decky 插件商店工程适配**：`plugin.json` 补充 1280×720 商店图 `docs/store-banner.png`；修正 LICENSE 版权；新增 `THIRD_PARTY_NOTICES.md`、`docs/STORE_SUBMISSION.md`、`scripts/check_store_compatibility.py`（22 PASS / 7 WARN / 0 FAIL）；`backend/` 迁至 `py_modules/node_fallback/`（Decky CLI 0.0.7 要求无自定义 backend）；删除 `defaults/defaults.txt`；新增 `store_paths.py` 兼容 Store 扁平 defaults 布局。
- **商店阻断（未解决，NO-GO）**：盗版资源内容合规、AI/LLM 条款、Store 构建缺 aria2/7zz 运行时、aria2 GPL 文本缺失等；**未提交 PR、未通过审核**，详见 `docs/STORE_SUBMISSION.md`。

## v0.58.25

- **链接健康联动**：游戏详情下载源显示健康标签（链接正常/提取码未验证/可能失效/未检测/检测中），并显示最近检测时间；不展示管理员错误详情。
- **优先选择健康源**：打开详情且健康数据到达后，若默认源可能失效、其他源为 ok/alive_pwd_unverified，自动选择第一个健康源（用户手动点选后不再覆盖）；手选可能失效源时提示可切换的健康源；未检测不切换，安装仍允许手动选任意源。
- 新增 `get_tianyi_catalog_link_health` callable 与后端健康查询（公开只读 `/api/catalog/link-health`，5 分钟缓存/失败 45s、LRU 200、最多 12 个 provider 并发查询）。
- 新增 77 条测试（后端 64 + UI 13）与 Node harness（280 checks）；4675 passed / 10 skipped。

## v0.58.24

- **备份恢复 2.0**：备份工具页「生成恢复计划（只读）」后可真正执行恢复；两次确认（计划摘要 → 最终确认），展示还原文件数/新增/覆盖/跳过/总字节/警告/需重建项，失败原样报错并可重试。
- 新增「覆盖现有文件」开关（默认关闭）：关闭时恢复只新增缺失文件、跳过同名文件并明确提示；开启需重新生成计划；执行完全以 plan.overwrite 为准。
- 恢复前显示目标状态目录、冲突/警告、不可撤销与失败自动回滚提示；busy 期间全部操作禁用；不自动删除备份包。
- 修复任务页 `loadDownloadQueue` 的依赖循环（`queueBusyRef` 防重入），挂载后只加载一次。
- 4598 passed / 10 skipped。

## v0.58.23

- **Mod 配置文件编辑器**：自动发现 BepInEx/config、SMAPI Mods/*/config*.json、MelonLoader Preferences、SKSE Plugins、ReShade.ini 等配置；游戏详情 Mod 区「Mod 配置文件」可查看/编辑/保存/恢复最近备份。
  - 保存前校验 JSON / BepInEx cfg 语法与 UTF-8、1MB 上限、路径/符号链接安全；写入前自动备份到 `mods/<game>/config_backups/`（保留 10 份），原子替换并保留权限位。
  - 新增 4 个 callable：`list_tianyi_game_mod_configs`、`read_tianyi_game_mod_config`、`save_tianyi_game_mod_config`、`restore_tianyi_game_mod_config_backup`。
- **Mod 自动更新检查**：打开 Mod 区后自动检查一次（5 分钟缓存/会话 TTL），静默失败、不自动更新；手动检查与错误重试保持；显示检查中/已检查与可更新角标。
- **修复 GameModSection 渲染 TDZ**：`canManage` 在 `useCallback` 依赖中先于声明导致首次渲染 ReferenceError（Mod 区加载失败）。
- **Nexus 提示**：仅支持 Nexus 压缩包下载直链；前端提前拒绝页面链接并提示使用直链，文案补充。
- 4588 passed / 10 skipped。

## v0.58.22

- 分页设置生效：游戏库读取 `settings.page_size`，统一 20–100（20/30/50/80/100），移除不可达 150/200；后端 store 默认 30、上限 100；首屏读取失败回退 30。
- i18n 动态模板：修正 `translateString` 匹配顺序（原文精确/全角短语 → 正则 → 归一化精确 → 短语），补全市场安装/存档恢复/备份导出/更新提示/卸载确认/分页等模板；清理畸形/重复词条；英文模式动态模板 0 中文残留（2809 向量验证）。
- 确认弹窗统一通过 `FdcConfirmModal`/`showFdcModal` 翻译英文模式标题/描述/按钮。
- 详情页社区、存档快照/Web 存档、启动配置区块各自增加错误边界，单个区块异常不再拖垮整页。
- 4463 passed / 10 skipped。

## v0.58.21

- QAM 设置 RPC 补齐 `auto_restart_steam` / `auto_check_updates`，HTTP 设置接口补齐 `catalog_url` / `community_nickname`；后台自动检查支持运行时启停，无需重启。
- Web Save Vault 跨设备恢复：不再信任云端 `manifest.base`，按当前设备存档候选根映射；校验 manifest `game_id`、目标路径/符号链接与 zip 条目/总解压大小上限（5000 项 / 1GiB / 单文件 256MiB）。
- TLS 降级默认关闭：GitHub 更新与百度扫码证书错误不再自动跳过校验，仅显式环境变量允许；百度 OpenAPI 接入内置 CA；补行为测试。
- 发布对齐：GitHub 与 Web 更新清单统一使用无 Node 运行时包（`RUNTIME_ONLY=aria2,7z`）。
- 4448 passed / 10 skipped。

## v0.58.20

- 云存档恢复冲突逐文件预览：显示本地/云端大小与时间，支持覆盖本地、跳过已有文件、保留两份（云端副本带 UTC 时间戳）。

## v0.58.19

- 全链路 TLS/CA 统一：所有云盘登录/下载、模拟器资源、Mod 市场、云存档与封面请求统一使用内置 cacert.pem；自检新增 TLS CA 与夸克扫码网络检查。

## v0.58.18

- 修复 SteamOS 证书链导致的夸克扫码无二维码：扫码/百度扫码会话改用内置 CA；aria2 下载优先使用插件内置 cacert.pem。

## v0.58.17

- GameModSection 增加错误边界：Mod 区渲染异常时只显示错误与重试，不再导致 Steam 游戏详情整页崩溃；同时加固 items/conflicts/profiles 数组归一化。

## v0.58.16

- 百度网盘下载参数失败时给出可操作提示（登录失效/风控/参数错误），并增加从 pan 首页 HTML 兜底提取 bdstoken。

## v0.58.15

- 修复模拟器资源 openpath 为空时报“资源缺少 ROM 文件名”：自动从分享文件中选择平台 ROM 或压缩包，标题匹配优先。

## v0.58.14

- 修复内置离线目录种子未生效导致游戏库仍为空：种子写入后同步更新 GameCatalog 的 csv_path 再加载。

## v0.58.13

- 已安装 Mod 支持版本检查与一键更新：Thunderstore/GameBanana/Nexus 来源、单项/全部更新、进度与失败清单、5 分钟缓存。

## v0.58.12

- 新增 Steam 创意工坊原生浏览：Steam Web API Key 配置、AppID 匹配/手输、搜索/分页/详情；内容由 Steam 客户端订阅下载，不在插件内覆盖安装。

## v0.58.11

- 新增 N网 Nexus Mod 市场：API Key 配置、游戏自动匹配、最新/热门/最近更新、关键词过滤、详情/文件、Premium 直链安装（免费账号引导网页下载）。

## v0.58.10

- 天翼云盘下载：直链接口返回 400 `response status is not successful` 时识别为登录态失效并提示重新扫码；Win 端遇 400 会自动刷新一次直链后重试。

## v0.58.9

- Mod 市场新增 N网搜索 / Steam 创意工坊快捷入口（外部浏览/订阅跳转）。

## v0.58.8

- 新增 GameBanana（香蕉网）Mod 市场：游戏自动匹配、搜索/分页、详情/文件选择、NSFW 过滤、一键安装；与 Thunderstore 市场并列。

## v0.58.7

- 修复扫码登录/本地 Web 服务端口占用：首选端口被占用时自动选择相邻空闲端口并持久化，不再直接报“端口已被占用”。

## v0.58.6

- Thunderstore 一键安装依赖：递归解析依赖树、拓扑排序、循环/深度保护、已安装跳过/版本覆盖、失败明细与安装进度。

## v0.58.5

- 新增 Thunderstore Mod 市场：社区自动匹配、搜索/分页、详情/版本、依赖展示、一键下载并安装到当前游戏 Mod 管理器。

## v0.58.4

- Web 账号/云存档默认地址改为从内置目录地址推导，不再在源码写死服务器地址。

## v0.58.3

- 全链路脱敏：扫码登录日志、错误信息、RPC 状态不出现 Cookie/Authorization/token；仓库文档移除服务器地址、后台路径与联系方式。

## v0.58.2

- 新增夸克网盘、迅雷网盘扫码登录：QAM 显示二维码、轮询扫码状态、成功后保存 Cookie/Authorization；手动凭据入口保留。
- 内置纯 Python 二维码生成（SVG），不依赖 Pillow。

## v0.58.1

- 新增迅雷网盘（pan.xunlei.com）下载：公开分享匿名解析、目录/分页、直链；可选 Authorization/Cookie 应对登录/风控。
- 设置页新增「迅雷网盘」凭据保存/检查/清除。
- 目录/提交/安装/任务/诊断支持 xunlei provider。

- 仓库不再同步 CSV 游戏库；运行时从 Web 目录拉取，CI/Release 不再校验本地目录 CSV。

## v0.58.0

## 夸克网盘安装链路

- 新增夸克网盘分享解析、转存、直链获取与安装后清理（`quark_client.py`）。
- 设置页新增「夸克网盘」：手动 Cookie 登录、登录/容量检查、清除登录。
- 目录、提交、安装计划、任务重试、诊断和换源均支持 `quark` provider。
- 夸克任务持久化精简 share_ctx（文件列表/saved_fids），不写入直链与 Cookie。
- 安装完成后尽力清理 `/freedeckCY` 转存文件，失败只告警。

## Web 账号与游戏级云存档

- 新增插件 Web 账号登录/退出（FreedeckCY Web 账号）。
- 每个游戏的「存档快照」新增「上传最新快照到云端」和云端「恢复此存档」。
- 云端恢复前自动创建 `*.freedeckcy-bak-*` 安全备份；支持跨设备恢复（目标目录按本机解析）。
- Web game_id 对插件本地 game_id 做稳定映射，符合服务端 64 字符/字符集限制。
- token 独立文件持久化（0600），不上日志；备份导出继续脱敏。

## 目录/封面

- Web 目录封面批量补齐：Steam CDN / SteamGridDB / libretro GitHub 代理 / 自动生成封面。

## 测试

- 夸克客户端与集成测试、Web 同步客户端/流程测试、UI i18n 回归通过。

# Changelog

本项目从 v0.1.0 起使用独立版本号（fork 自 Freedeck，与上游 0.2–0.3 不连续）。

## v0.47.0

### P1.4 Node 依赖 MVP：纯 Python 云上传 / 分享解析 + 可选无 node 打包

- 新增 `py_modules/cloud_crypto.py`：纯 stdlib AES-128-ECB（PKCS#7）、RSA PKCS#1 v1.5、MD5、JS 兼容 `md5Signature`、HMAC-SHA1，已用 NIST/RFC 向量与 Node 输出对拍。
- 新增 `py_modules/tianyi_cloud_upload.py`：天翼云 OpenAPI/分片上传/提交/列版本/下载纯 Python 实现，覆盖签名头、AES 参数、RSA 加密、10MB 分片与 sliceMd5。
- 新增 `py_modules/tianyi_share_resolver.py`：分享链接纯 Python 解析与 JS 兼容信封，node 只作只读兜底。
- `tianyi_client.py` 增加 `FREEDECKCY_CLOUD_IMPL=auto|python|node` 开关：`auto` 默认纯 Python 优先，仅 Python 模块不可用时回退 Node；上传写操作不会因业务错误自动重试 Node。
- `diagnostics_flow.py` 将 node 运行时缺失从 fail 改为 warn（纯 Python 实现启用时），不再误报云存档不可用。
- `make runtime RUNTIME_ONLY=aria2,7z` / `scripts/fetch_runtime.sh --only aria2,7z` 可跳过 node；默认打包行为仍包含 node，便于回退。
- 新增 `docs/CLOUD_UPLOAD_PROTOCOL.md`、`tests/test_cloud_crypto.py`、`tests/test_cloud_upload_py.py`、`tests/test_share_resolver_py.py`、`tests/test_cloud_impl_switch.py`、`tests/test_packaging_runtime.py`。
- 2951 → **3213 tests**（Linux CI）；Node 移除的下一步是把默认 runtime/Release 切到无 node 构建。

## v0.57.1

- 修复插件更新检查误把 GitHub Windows 客户端发布（`win-v*`）识别为插件新版本的问题。
- GitHub 更新检查改为读取 release 列表，跳过 `win-*`、`desktop-*` 等 Windows 客户端发布，再选择最新插件版本。
- 新增更新检查回归测试。

## v0.57.0

### 自动更新检查结果通知

- QAM 主界面轮询会读取面板新增的 `installed_updates`；后台自动检查发现可更新游戏时弹出一次 toast：「发现 N 个游戏可更新，可在『已安装』页更新」。
- 同一 `updated_at + count` 只提示一次，避免轮询重复打扰；手动检查结果同样触发。
- 补充英文词典条目，保持中英双语覆盖。
- 3408 tests（本版仅 UI/通知与文案，无新增测试）。

## v0.56.0

### 后台自动检查游戏更新

- 新增设置 `auto_check_updates`（默认开启）：服务启动 45 秒后及每 6 小时后台调用 `check_installed_updates()`，自动建立旧记录基线并刷新可更新数量。
- 面板状态新增 `installed_updates`：`{count, checked, updated_at, message}`，供 QAM/本地页面展示最近检查结果。
- QAM 设置 → 安装行为新增「自动检查游戏更新」开关；关闭后仅手动「检查更新」生效。
- 后台检查失败只记日志，不阻塞启动/面板；任务在 `shutdown()` 中取消。
- 新增 `tests/test_auto_update_check.py`（4 个用例）。
- 3404 → **3408 tests**。

## v0.55.0

### 已安装游戏更新检测 + 一键更新

- 新增 `TianyiInstalledGame.catalog_signature`：对目录条目的 game_id/title/down_url/pwd/platform/size_bytes/openpath/server/steam_appid 做确定性 sha256；安装完成/扫描补录时写入基线。
- 新增 `check_installed_updates()`：签名变化即报告可更新；旧记录首次检查只写基线、不误报；目录缺失条目跳过。
- 新增 `update_installed_game(game_id)`：复用重新安装链路，覆盖安装并刷新基线；任务进入原生任务中心。
- 新增 RPC `check_tianyi_installed_updates` / `update_tianyi_installed_game`，HTTP `GET /api/tianyi/installed/updates` / `POST /api/tianyi/installed/update`。
- 原生游戏库「已安装」页新增「可更新」徽章、单游戏「更新」和「全部更新」、确认弹窗（说明覆盖安装/存档保留）。
- 新增 26 + 22 + 15 个离线测试，覆盖签名、基线、视图字段、RPC/HTTP 契约与 UI 契约。
- 3337 → **3404 tests**。

## v0.54.0

### 安全加固：目录导入 HTTP 默认关闭 + 无 node 发布检查

- `POST /api/tianyi/catalog/import` 与 `/catalog/rollback` 默认返回 403；必须显式设置 `FREEDECKCY_ALLOW_CATALOG_HTTP=1` 才启用。QAM 原生设置走 RPC，不受影响。
- `scripts/check_release.py` 新增 `--allow-no-node`：可校验无 node 的 runtime/发布 zip；`--zip` 配合使用时不再要求 node 条目。默认行为保持要求 node。
- 新增/扩展测试：HTTP 默认 403、显式开启后转发、node-free zip 通过/拒绝两条路径。
- 3337 → **3341 tests**。

## v0.53.0

### i18n 全角标点归一化 + Release 必需纯 Python 云模块

- 英文模式下动态模板中的全角标点（`（）「」；！？、`）归一化为 ASCII，避免出现 “Download list（3）” 之类的混排；仅影响 en 输出，中文原文不变。
- Release zip 结构校验新增 3 个必需模块：`cloud_crypto.py` / `tianyi_cloud_upload.py` / `tianyi_share_resolver.py`，防止无 node 包丢失纯 Python 云实现；同时保留“拒绝 node 目录”断言。
- 新增 `tests/test_release_hardening.py`（2 个契约测试）。
- 3335 → **3337 tests**。

## v0.52.0

### P2 收尾：i18n 词表补齐、目录导入加固、云实现检查与无 node CI

- 英文词典补齐：新增 141 条映射（49 条静态 UI + 92 条插值短语），`translateString` 模拟下 1000/1000 静态中文文案可翻译，动态模板残留中文词从 60 降到 1；新增 `tests/test_i18n_coverage.py` 覆盖词表结构/合并/回退/wiring。
- 目录导入/回滚加固：拒绝源文件与目标相同（含软链/硬链）、备份唯一命名 + 最多保留 5 份、忽略符号链接备份、按文件名时间戳排序回滚、加载失败自动恢复旧清单、原子 meta 写入；新增 27 个离线测试。
- 云上传：新增真实 HTTP mock E2E（上传/分片/提交/列版本/下载 26 请求序列）与协议固定向量测试；无 node 打包 CI 新增 job，`scripts/verify_no_node_package.py` 校验 zip 结构并在 PATH 无 node 下跑离线冒烟。
- 诊断新增 `cloud_impl` 检查：报告实现开关、纯 Python 模块可导入性、Node 是否可用/必需；node 缺失在 auto/python 下只 warn。
- 目录导入/回滚、自动重启、i18n、无 node 发布等文档同步。
- 3235 → **3335 tests**。

## v0.51.0

### P2-6 目录回滚

- 新增目录回滚：读取最近一份 `catalog.csv.bak-<时间戳>`，校验后原子恢复并立即重新加载；回滚前再保留一份 `before-rollback` 副本。
- 远程目录更新也会在替换前保留备份，手动导入与远程更新都可回滚。
- QAM 设置 → 路径 → 游戏目录新增“回滚到上一份目录”按钮；同时提供 `rollback_tianyi_catalog` RPC 与 `POST /api/tianyi/catalog/rollback`。
- 新增 3 个回滚测试（无备份、备份损坏、正常恢复）。
- 3232 → **3235 tests**。

## v0.50.0

### P2-6 手动导入本地目录 CSV

- 新增“手动导入本地目录 CSV”：校验表头/下载域名/重复 game_id → 备份旧清单 → 原子替换 → 立即重新加载目录。
- 默认仍随包分发；导入失败时旧清单保持不变；成功后保留 `catalog.csv.bak-<时间戳>` 备份。
- QAM 设置 → 路径 → 游戏目录新增路径输入与“校验并导入本地目录”按钮；同时提供 `import_tianyi_catalog_csv` RPC 与 `POST /api/tianyi/catalog/import`。
- 新增 `tests/test_catalog_import.py`（6 个用例）。
- 3226 → **3232 tests**。

## v0.49.0

### ROADMAP 9.3：安装完成后可选自动重启 Steam

- 新增设置 `auto_restart_steam`（默认关闭）：安装成功且写入 Steam 快捷方式后，延迟 3 秒调用已有的 `_restart_steam_best_effort()` 重启 Steam，免去手动重启才能在库中看到新游戏。
- 默认关闭并带明确说明，避免在游戏/下载进行中误重启；后台任务 best-effort，失败只记日志，不影响安装结果。
- QAM 设置 → 安装行为新增开关；HTTP/Panel state/state.json 全链路同步。
- 新增 `tests/test_auto_restart.py`（5 个用例）。
- 3221 → **3226 tests**。

## v0.48.0

### P1.4 完成：Release 默认无 Node（包体 55.8MB → 约 10.9MB）

- GitHub Release 打包默认使用 `RUNTIME_ONLY=aria2,7z`：zip 不再包含约 90MB 的 Node 运行时，默认包从 ~55.8MB 降到约 **10.9MB**。
- 云上传/列版本/下载/分享解析默认走纯 Python；`FREEDECKCY_CLOUD_IMPL=auto|python|node` 仍可切换，本地构建/回退包可继续用 Node。
- release workflow 校验 zip 必需 aria2c/7zz 且**显式拒绝 node 目录**，防止回退时误把 node 带回默认包。
- `make runtime` 本地默认行为不变（aria2+7z+node），便于开发和对比；CI 主流程仍保留 node runtime 冒烟。
- 测试 3213 → **3221**（新增 release workflow 无 node 契约测试）。

## v0.46.0

### P0 拆分阶段 4D/4E/4F：本地导入、共享配置、Save Vault 域迁出

- 新增 `local_import_flow.py`（`LocalImportFlowMixin`，14 方法 / 571 行）：本地扫描/导入、快捷方式、feature 状态/备份路径 helper。
- 新增 `profiles_flow.py`（`ProfilesFlowMixin`，31 方法 / 971 行）：游戏 Profile CRUD/应用、安装期 override、共享配置与评分。
- 新增 `save_vault_flow.py`（`SaveVaultFlowMixin`，15 方法 / 714 行）：Save Vault 快照索引、备份导出/检查/恢复计划。
- `tianyi_service.py` 从 3,123 行降到 **1,004 行**（净减 2,118 行）；基类追加 3 个 mixin，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- **P0 目标达成**：主文件首次低于 1,500 行，全部业务域已完成 mixin 化；新增 `tests/test_phase4_final_mixins.py`（4 个契约测试）。
- 2931 → 2941 tests（Linux CI）。

## v0.45.0

### P0 拆分阶段 4A/4B/4C：任务、已安装、时长/库偏好域迁出

- 新增 `tasks_flow.py`（`TasksFlowMixin`，24 方法 / 725 行）：任务持久化/恢复/隔离/刷新与暂停/重试/诊断/清理 RPC。
- 新增 `installed_flow.py`（`InstalledFlowMixin`，14 方法 / 699 行）：已安装记录/列表/启动/校验/体检/修复/重装/扫描/打开目录。
- 新增 `playtime_flow.py`（`PlaytimeFlowMixin`，10 方法 / 539 行）：游玩会话/动作回调/库页时长/统计聚合。
- 新增 `library_flow.py`（`LibraryFlowMixin`，7 方法 / 112 行）：收藏/隐藏/最近游玩/我的游戏。
- `tianyi_service.py` 从 5,027 行降到 3,123 行（净减 1,904 行）；基类追加 4 个 mixin，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- `_format_playtime_seconds` 下沉 `service_common.py`；任务/已安装/时长/库偏好的测试 patch 目标同步迁移。
- **Web 联调**：确认插件默认目录地址已指向 `https://<your-freedeckcy-server>/catalog.csv`，目录签名校验通过（7,084 行）；实测 Web 的 `/api/update/latest` 仍停留在 v0.36.0，插件更新检查改为「自有服务器有更新时优先，否则回退 GitHub」，避免旧 Web 清单压住 GitHub 新版本。
- 新增 `tests/test_phase4_flow_mixins.py`（4 个契约测试）与 `test_update_flow.py` 回退测试。
- 2913 → 2931 tests（Linux CI）。

## v0.44.0

### P0 拆分阶段 3B/3C/3D：登录、目录/封面、面板域迁出

- 新增 `login_flow.py`（`LoginFlowMixin`，33 方法 / 973 行）：登录 URL/态、百度网页扫码/OpenAPI、天翼扫码与采集启停。
- 新增 `catalog_flow.py`（`CatalogFlowMixin`，13 方法 / 398 行）：目录加载/更新签名/更新 RPC。
- 新增 `cover_flow.py`（`CoverFlowMixin`，19 方法 / 738 行）：封面缓存、Steam 封面解析、ProtonDB/HLTB。
- 新增 `panel_flow.py`（`PanelFlowMixin`，7 方法 / 245 行）：面板刷新窗口/缓存失效/任务中心聚合。
- `tianyi_service.py` 从 7,232 行降到 5,027 行（净减 2,185 行）；基类追加 4 个 mixin，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- `_format_hours_value` 下沉 `service_common.py`；`PANEL_POLL_MODE_IDLE` 由主文件从 `panel_flow` re-export；登录采集/目录测试 patch 目标同步迁移。
- 修复 `test_post_process_exception_stays_pending_then_retries` 的调度等待竞态（等待旧 job 排空后再触发退避重试），连续 5 次稳定通过。
- 新增 `tests/test_login_flow_mixin.py`（5 个）与 `tests/test_catalog_cover_panel_mixin.py`（6 个）契约测试。
- 2894 → 2913 tests（Linux CI）。

## v0.43.0

### P0 拆分阶段 3A：登录采集域迁出

- 新增 `login_capture_flow.py`（`LoginCaptureFlowMixin`，29 方法 / 1,177 行）：天翼扫码状态机底层、Cookie 采集（CDP / Cookie DB）、采集循环、本地 Web 探活。
- `tianyi_service.py` 从 8,347 行降到 7,232 行（净减 1,115 行）；基类追加 `LoginCaptureFlowMixin`，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- `LocalWebNotReadyError` 下沉到 `service_common.py`，主文件保持 re-export；9 个采集常量随迁到新模块。
- 新增 `tests/test_login_capture_flow_mixin.py`（5 个契约测试）。
- 2886 → 2894 tests（Linux CI）。

## v0.42.0

### P0 拆分阶段 2B：云存档域迁出

- 新增 `cloud_save_flow.py`（`CloudSaveFlowMixin`，16 方法 / 722 行）：上传状态机、自动上传/gamewatch、指纹、7z 打包 + manifest、上传任务主体。
- 新增 `cloud_save_restore_flow.py`（`CloudSaveRestoreFlowMixin`，13 方法 / 996 行）：恢复状态机、云端版本列表、恢复 plan/apply、模拟器恢复计划。
- 新增 `cloud_path_flow.py`（`CloudPathFlowMixin`，26 方法 / 1,195 行）：路径/Proton 前缀/时间解析、legacy 备份迁移、manifest 解析、候选发现、下载解压、恢复目标与 copy plan。
- `tianyi_service.py` 从 11,103 行降到 8,347 行（净减 2,756 行）；基类追加三个 Cloud mixin，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- 10 个 `CLOUD_SAVE_*` 常量按使用模块归属，`CLOUD_SAVE_DATE_FORMAT` / `CLOUD_SAVE_SCAN_MAX_DEPTH` / `CLOUD_SAVE_INSTALL_FALLBACK_DIRS` 保留主文件 re-export；云存档测试的 4 处模块级 patch 目标迁移。
- 新增 `tests/test_cloud_save_flow_mixin.py`（7 个契约测试）。
- 2871 → 2886 tests（Linux CI）。

## v0.41.0

### P0 拆分阶段 2A：安装 / 卸载域迁出

- 新增 `install_flow.py`（`InstallFlowMixin`，27 方法 / 1,085 行）：卸载预览与执行、安装入口/计划构建/建任务、分组恢复与后处理退避、后处理任务调度、安装前自检。
- 新增 `install_post_flow.py`（`InstallPostFlowMixin`，26 方法 / 1,132 行）：安装目录锁、下载收尾主流程、归档校验与重下、staging 解压/合并、可执行文件定位、Steam/模拟器注册。
- `tianyi_service.py` 从 13,226 行降到 11,103 行（净减 2,123 行）；基类追加 `InstallFlowMixin` / `InstallPostFlowMixin`，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- `service_common.py` 补齐 `_describe_exception` / `_now_wall_ts` / `_dir_size_bytes` / `_format_size_bytes` / `_disk_free_bytes` / `_is_terminal` / `_share_provider` / `_is_tianyi_share_url` / `_is_baidu_share_url` / `ArchiveRepairScheduled` / `InstallRetryable` 等 13 个符号；常量按使用模块归属并 re-export。
- 32 处模块级 patch 目标迁到 `install_flow` / `install_post_flow`；新增 `tests/test_install_flow_mixin.py`（6 个契约测试）。
- 2859 → 2871 tests（Linux CI）。

## v0.40.0

### P0 拆分阶段 1C：Diagnostics + Storage 域迁出

- 新增 `diagnostics_flow.py`（`DiagnosticsFlowMixin`，16 方法 / 660 行）：诊断信息/自检/诊断包导出、存储清理扫描与执行、存储位置选项、下载队列只读统计、模拟器健康检查与修复计划、`_plugin_version`。
- `tianyi_service.py` 从 13,866 行降到 13,226 行（净减 640 行）；基类追加 `DiagnosticsFlowMixin`，`main.py` / `tianyi_http.py` 的 RPC/HTTP 契约不变。
- `_redact_text` / `_runtime_arch_name` / `_tail_text` / `_task_to_view` / `_write_private_file` 下沉到 `service_common.py`，`tianyi_service` 保持 re-export；`tests/test_diagnostics.py` 的 2 处模块级 patch 目标迁到 `diagnostics_flow`。
- 新增 `tests/test_diagnostics_flow_mixin.py`（6 个契约测试：MRO、方法可达、helper 归属、patch 目标、主文件无重复、无反向 import/行数预算）。
- 2853 → 2859 tests（Linux CI）。

## v0.39.0

### P0 拆分阶段 1D：Community 域迁出

- 新增 `community_flow.py`（`CommunityFlowMixin`，20 方法 / 442 行）：社区 API base / 设备 ID 上下文与昵称、作者归一化，server/local 同形 payload 归一化（评论字段形状固定），评论/点赞/点踩/举报/删除的远端优先 + 本机回退，本机离线队列 flush、待同步计数与已同步标记。
- `tianyi_service.py` 从 14,340 行降到 13,866 行（净减 474 行）；`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin)`，公共 RPC / HTTP 契约不变。
- `COMMUNITY_BANNED_MESSAGE` 定义搬到新模块，由 `tianyi_service` re-export（`main.py` import 面不变）；`_is_within_dir` 下沉到 `service_common.py`，主文件与新模块都从底座 import；`tests/test_shared_profiles.py` 的 1 处 monkeypatch 目标迁到 `community_flow`。
- 新增 `tests/test_community_flow_mixin.py`（9 个契约测试：MRO、20 个方法可达、常量位置、禁止反向 import、行数预算、主文件不重复定义）与 `tests/test_service_contract.py`（48 个服务/RPC 契约快照：mixin 继承、导入面、各业务域关键方法、RPC 映射、模块边界）。
- 2744 → 2853 tests（Linux CI）。

## v0.38.0

### P0 拆分阶段 1B：Mods 域迁出

- 新增三个 mixin 模块：`mods_flow.py`（`ModsFlowMixin`，57 方法）、`mod_install_flow.py`（`ModInstallFlowMixin`，24 方法）、`mod_profile_flow.py`（`ModProfileFlowMixin`，10 方法），共 91 方法 / 2,732 行从 `tianyi_service.py` 迁出。
- `tianyi_service.py` 从 17,130 行降到 14,340 行；`class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin)`，公共 RPC / HTTP 契约不变。
- 新增 `service_common.py`（`_safe_int` / `_launch_external`）；`MOD_*` 常量迁到实际使用模块，11 处测试 monkeypatch 目标同步更新。
- 新增 `tests/test_mods_flow_mixin.py`（6 个契约测试：MRO、关键方法、常量位置、禁止反向 import、行数预算、无重复方法）。
- 2738 → 2744 tests（Linux CI）。

## v0.37.1

### 原生任务中心增强

- **任务视图**：`_task_to_view()` 补充 `file_size/created_at/group_id/group_total/provider`；`task_center.build_task_view()` 新增 `size_bytes/downloaded_bytes/eta_seconds/group_total/group_id`，`actions` 增加 `fallback_retry` 与 `diagnose`。
- **任务页签**：进行中行显示已下载/总大小、剩余时间与分卷角标；失败行支持「换源重试」「诊断」（阶段/原因/建议弹窗）；最近任务行支持移除；批量暂停按实际可暂停任务数禁用；页面隐藏时跳过 1.5s 轮询。
- 复用既有 `retry_tianyi_task_with_fallback` / `diagnose_tianyi_task`，不新增 callable；移除仍只删任务记录、保留已下载文件。
- 新增 30 个测试（6 个任务中心 + 24 个发布预检）；插件 2738 tests（Linux CI）。

## v0.37.0

### 原生任务中心 + 日志路径可配置

- **原生任务中心**：原生游戏库新增「任务」页签，分「进行中 / 失败 / 最近完成」三组，展示阶段、进度百分比、速度、文件名、更新时间与安装状态；仅任务页签打开时每 1.5s 轮询，切页即停。
- **任务操作**：单任务暂停 / 继续 / 重试 / 移除（移除只删任务记录，不删已下载文件）；批量「全部暂停 / 全部继续 / 全部重试」，重试返回成功/失败汇总。
- **callable**：新增 `get_tianyi_task_center`（`recent_limit` 1–100，默认 20），聚合统计与分类列表；聚合逻辑在纯函数模块 `task_center.py`（无副作用、JSON-safe）。
- **日志路径可配置**：支持 `FREEDECKCY_LOG_FILE` 覆盖日志路径，支持 `~` 展开；仅接受绝对路径且父目录已存在，不自动创建目录；非法/不可用值回退默认 `/tmp/freedeckcy.log`（Windows 无 `/tmp` 时回退系统临时目录）。
- `scripts/doctor.sh` / `make doctor` 同步使用 `FREEDECKCY_LOG_FILE`：显示实际日志路径，并按该路径检查大小与最近错误。
- 新增 159 个测试；插件 2708 tests（Linux CI）。

## v0.36.0

### Mod Profile 导出/导入

- 游戏详情「Mod 配置」新增导出：当前已应用 Profile 或当前启用集合 → JSON 文件（下载目录默认/自定义路径），0600 原子写，sha256。
- 导入：选择 JSON → 检查摘要（配置名/游戏/Mod 数/时间/警告）→ 匹配计划（matched/missing/version_mismatch/unknown）→ 确认后应用匹配项（启停 + priority）；版本不匹配不自动应用。
- 导出内容脱敏：不含绝对路径/device_id/token/env；单文件 ≤1MB、≤500 Mod。
- 插件 2549 tests passed。

## v0.35.0

### 从链接安装 Mod（Thunderstore / 直链）

- 游戏详情「Mod」新增「从链接安装」：支持 Thunderstore 页面/版本页/直链 zip、https 直链 zip。
- 安全校验：仅 https、拒绝 localhost/私网字面量/userinfo/非 443 端口/路径穿越；重定向逐跳校验；下载 2GB/300s 上限；流式写盘 + sha256。
- 下载后走现有解压/元数据/归档/安装链路；metadata sidecar 记录来源（kind/url/page_url/namespace/name/version/community/sha256/downloaded_at），列表合并展示来源。
- 依赖只告警不自动下载；前端确认第三方代码风险。
- 不做站内搜索/抓取，只安装用户主动提供的链接。
- 插件 2399 tests passed。

## v0.34.0

### Mod 加载器生命周期

- 加载器卸载（默认保留 Mod）与「卸载并删除 Mod」危险确认。
- 加载器安装备份列表/恢复；恢复前确认，失败回滚。
- 原生 Mod 扫描/启用/禁用：BepInEx/MelonLoader/SMAPI；SKSE/ReShade 不支持时明确提示。
- 打开原生 Mod 目录；与插件 Mod 管理目录区分。
- 插件 2017 tests passed。

## v0.33.0

### Mod 管理器完整生命周期（本地）

- **压缩包**：zip/tar/tgz/7z/rar；内置 7zz/系统 7z；路径穿越/符号链接/大小上限拒绝。
- **加载器**：检测 BepInEx/MelonLoader/SMAPI/SKSE/ReShade（Unity/Mono/IL2CPP/游戏标题启发式），从用户本地目录/压缩包安装，覆盖文件备份与回滚。
- **元数据**：SMAPI/Thunderstore/BepInEx/MelonLoader/ReShade manifest/README 识别名称/版本/作者/依赖；元数据 sidecar；安装结果显示。
- **依赖与顺序**：缺失/版本不匹配/循环依赖/拓扑加载顺序，仅警告不阻断。
- **游戏更新**：Steam appmanifest buildid/last_updated 记录；游戏更新后提示 Mod 可能失效，不自动重装。
- **打开目录**、安装/列表 metadata、UI 加载器卡/依赖卡/更新卡。
- QA 修复：更新检测优先真实 catalog Steam AppID 并显式扫描 Steam 库；tar/zip/7z 条目上限与 7z 超时；扁平压缩包用包名回退；旧 Mod 无 metadata sidecar 惰性回填；7z 解压内部复检/越界清理；卸载删 sidecar；过滤 `__MACOSX`/`.DS_Store`。
- 插件 1913 tests passed。

## v0.32.0

### 本地 Mod 管理器（P0）

- 游戏详情新增「Mod」：本地 zip/目录导入、安装/卸载、启用/禁用、优先级/覆盖顺序、冲突提示、一键恢复原版。
- 安装前备份被覆盖原文件；禁用/卸载按当前启用集合重新计算，自动还原/切换胜者；游戏更新导致目标文件变化时标记冲突不静默覆盖。
- 每游戏 Mod Profile：保存当前启用集合、应用、删除；支持默认「配置 N」。
- Mod 文件存放在独立目录，不直接散落游戏目录；限制 5000 文件/2GB，拒绝路径穿越/符号链接；Mod 为第三方代码，UI 有备份/反作弊警告。
- 7z/rar 暂不支持，提示转 zip/文件夹。
- 插件 1393 tests passed。

## v0.31.0

### 本地导入 / 存档版本 / 备份迁移 / 环境健康 / 游玩统计 / 配置评分

- **本地游戏导入**：扫描下载/安装目录，识别平台/模拟器/标题，匹配目录，去重；扫描后一键导入可导入项（ROM 记录/快捷方式，压缩包标记 planned）。
- **Save Vault 存档快照**：游戏详情新增快照列表、创建、删除、只读恢复计划；本地索引元数据，不复制存档。
- **备份与迁移**：设置页导出状态备份包、检查包、只读恢复计划；不自动恢复。
- **模拟器环境健康**：检查各平台安装/版本/BIOS/固件/keys，展示问题与只读修复建议。
- **游玩统计**：本周/本月/全部总时长、Top 5、平台分布、最近游玩。
- **下载队列只读面板**：队列统计与前几条，不替换现有下载执行链路。
- **共享配置评分**：卡片/预览显示平均分、人数、我的评分、兼容标签、适配版本，支持 1–5 星评分。
- Web 1.13.0：评分 API/热门排序/兼容标签，公共详情页社区配置发现与评分。
- 插件 1256 tests passed；Web 78 tests passed。

## v0.30.0

### 游戏启动配置分享（社区配置）

- 详情页「启动配置」新增「分享到社区」：只上传用户明确勾选的字段；环境变量默认不分享，可逐个 key 勾选；提交后显示“等待管理员审核”。
- 新增「社区配置」：按游戏列出已审核配置（作者/平台/更新时间/下载量/备注/参数摘要），支持预览、应用、举报。
- 应用前只读预览；应用时默认不应用环境变量，需在预览中逐项勾选；PC 应用后提示重启 Steam。
- 服务端（Web 1.10.0）先审后发，危险环境变量（PATH/LD_*/STEAM_COMPAT_*/XDG_* 等）拒绝；插件端二次过滤。
- 新增 38 个测试；插件 762 passed，Web 62 passed。

## v0.29.0

### 游戏启动配置中心（Per-Game Profile）

- 新增游戏启动配置：启动参数、Proton 工具、模拟器额外参数、环境变量、备注；按 `game_id` 持久化到 `game_profiles.json`（0700/0600、原子写、5000 条上限）。
- 已安装 PC：应用为 Steam 快捷方式 LaunchOptions（`freedeckcy:tianyi:<token>` + 参数）和 per-game Proton 映射；保存后提示重启 Steam 生效。
- 已安装模拟器：重写 `launch-freedeckcy.sh`，追加参数、注入环境变量；3DS CIA 无法应用时明确提示。
- 未安装游戏：先保存，安装/扫描补快捷方式时自动应用。
- 详情页新增「启动配置」区：加载/保存/恢复默认，显示已应用/安装后生效/需要重启 Steam。
- 新增 39 个测试；插件 724 passed。

## v0.28.20

### 社区治理 / 评论增强 / 离线队列

- Web 1.7.0：评论点赞与「最热」排序、举报、设备封禁、管理员社区面板（统计/搜索/删除/封禁/处理举报）。
- 插件详情页：最新/最热排序、评论点赞、举报、待同步标记、封禁后只读；设置页新增「社区昵称」。
- 离线队列：服务端不可达时评论/点赞/点踩写入本机并排队，恢复后自动补发；封禁 403 不写本地。
- 评论作者使用社区昵称；空昵称显示「匿名玩家」。
- 新增 41 个插件测试 + 8 个 Web 治理测试；插件 685 passed，Web 34 passed。

## v0.28.19

### 收藏 / 最近 / 隐藏 + 批量安装 + 共享评论

- **我的**：游戏库新增「我的」Tab，含收藏 / 最近 / 隐藏三个货架；详情页可收藏、隐藏。
  隐藏的游戏会从主目录列表中排除，但仍可在「我的 → 隐藏」找回；最近按本机启动/安装时间排序。
  偏好保存在 `<state>/library_prefs.json`（0700/0600、原子写）。
- **批量安装**：游戏库目录页新增「批量」；选中最多 20 个游戏后一次提交，后端按顺序
  调用安装计划并创建下载任务，单个失败不中断，返回成功/失败汇总。
- **共享评论/点赞**：Web 系统 1.5.0 新增 `/api/community/*`（匿名 device_id、评论/点赞、
  限流、管理员删除）；插件优先调用服务端，成功显示「共享」，404/网络失败自动回退本机存储
  并显示「本机/离线」。未升级 Web 系统时行为与 v0.28.18 一致。
- 新增 37 个测试（偏好/批量/社区客户端/隐藏过滤）；644 passed。

## v0.28.18

### 游戏详情页评论 / 点赞 / 点踩

- 每个游戏详情页新增「玩家评价」区：点赞、点踩、评论列表与发表评论（最长 500 字）。
- 点赞/点踩为单选可取消：再次点击同一反应取消；点赞/点踩计数即时更新。
- 评论保存在本机 `~/.local/share/freedeckCY/community.json`（目录 0700、文件 0600，原子写入）；
  每个游戏最多保留 200 条，删除仅允许本机评论。当前没有共享社区后端，详情页已标注「保存在本机」。
- 新增 8 个回归测试（反应切换/计数、评论增删、长度与空内容、持久化权限、损坏文件回退）；607 passed。

## v0.28.17

### P0：更新/清理/重装闭环

- **插件内一键更新**：新增 callable `prepare_tianyi_update_install`，返回匹配当前架构的更新包
  URL / SHA256 / 版本；设置 → 诊断新增「安装更新」按钮，直接调用 Decky 原生安装器
  （`utilities/install_plugin`），在 Decky 弹窗确认后自动下载、校验、覆盖并重载插件。
  失败或 Decky 不支持时仍可回退「下载更新包」手动安装。
- **存储清理中心**：新增 `storage_cleanup.py` + 设置「清理」页；扫描插件更新包、
  `*.freedeckcy-*` 隔离坏文件/半成品、历史云存档备份，按类别显示数量/占用；
  只删除可安全重新获取的类别（更新包、隔离文件），历史备份默认保留。
- **体检/校验直接重装**：已安装卡片校验发现 `needs_reinstall` 时按钮变为「重新下载」；
  健康中心新增「重新下载（N）」批量入口，按原安装目录重新创建下载任务（最多 20 个），
  单个失败不中断，完成后刷新已安装列表。
- 新增 12 个回归测试（更新准备/存储清理/批量重装）；599 passed。

## v0.28.16

### 失败任务批量重试

- 新增 callable `retry_all_tianyi_tasks` → `retry_all_failed_tasks()`：按列表顺序重试全部
  `status=error` / `install_status=failed|gave_up` 的任务，最多 50 个；单个任务失败不会中断后续，
  返回 `{attempted, succeeded, failed, results, errors}`。
- QAM 下载列表新增「全部重试」按钮：网络恢复后一键恢复失败任务；完成后 toast 汇总成功/失败，
  并刷新面板状态。
- 每个任务仍走原有「重试」链路（含文件已完整直接重装、自动换源一次）；活动/已完成任务不会被批量重试。
- 新增 2 个回归测试覆盖顺序、单任务异常继续、无可重试任务与自动换源标记；587 passed。

## v0.28.15

### Range 续传探测

- 新增 `probe_resume_support()`：对下载直链发 `Range: bytes=0-0`，只看响应头判断是否支持续传
  （206 / `Content-Range` / `Accept-Ranges: bytes` 为支持；200 且无 Range 头为不支持；
  异常、非 200/206 状态、非法 URL 一律保守按支持处理）。
- 恢复/换链路径在存在半成品时探测一次：支持则继续 `changeUri` 保留进度；
  不支持则记录 `resume unsupported` 日志、隔离半成品并从 0 重新下载，避免反复续传卡死。
- 正常下载路径不增加探测请求；结果写入日志，便于排查线路问题。
- 新增 10 个用例覆盖探测四种结果、异常兜底、header 合并，以及恢复路径的换链/重下分支。
- 585 passed。

## v0.28.14

### 已安装游戏校验 / 修复

- 新增「体检」：一次扫描全部已安装游戏，汇总正常/异常/需重下；可直接修复所有可修复项（需重下的除外）。
- 已安装卡片新增「校验」：检查安装目录、主程序/ROM、Steam 快捷方式。
- 一键修复：重建快捷方式、Proton 映射和 Steam 四件套封面。
- 文件缺失时明确提示需要重新安装，不假装修复成功。
- 已安装卡片执行校验后弹出逐项检查结果。

### 下载失败换源

- 失败任务新增「诊断」：阶段、原因、建议、是否可换源。
- 当前源重试失败时自动切换同游戏备用源（只切一次）。
- 失败任务新增「换源」：在同一游戏的天翼/百度源之间切换后重新创建任务。
- 旧任务保留，便于对照失败原因。
- 非 Steam 游戏缺 logo 时用竖版/横版封面兜底。

### 安装前环境自检

- 新增 `preflight_install` / callable `preflight_tianyi_install`：检查下载/安装目录可写性、
  上级目录与磁盘剩余空间（低于 512MB 报异常），缺失目录不会在自检阶段创建。
- 设置页新增「环境」页，可手动检查并逐项查看路径、状态和建议。
- 安装确认弹窗自动附带环境检查结果；异常时展示警告，按钮改为「仍然下载」，
  不阻断有意的继续安装。
- 新增 20 个回归测试，覆盖安装前自检、已安装校验/修复、体检、任务诊断与换源。

## v0.28.13

- 插件更新行的「当前/最新」补入英文词表，输出 Current / Latest。
- 继承 v0.28.12 的存储动态标签、v0.28.11 顶栏贴合、v0.28.10 语言切换修复。
- 555 passed。

## v0.28.12

### 存储动态标签英文化

- 后端 `storage_options.py` 返回的“内置硬盘 / SD 卡 / 外置 / 剩余”等动态标签补入词表。
- 增加 `（剩余 N）` 动态规则，输出 `(Free N)`。
- 配合 0.28.11 顶栏贴合与 0.28.10 语言切换修复。
- 555 passed。

## v0.28.11

### 游戏库顶栏贴合状态栏

- 游戏库根节点顶部安全区 72px → 40px。
- 顶部固定遮罩 60px → 40px，顶栏紧贴 Steam 状态栏，不再有空隙。
- 与 v0.28.10 的语言 observer/切换修复一起发布。
- 555 passed。

## v0.28.10

### 语言 observer 不再回退到错误 document

- 真机确认：组件在共享 context 里拿不到 root ref 时，旧代码回退到全局 `document`，observer 监听错文档。
- 现在只使用真实 root 的 `ownerDocument`，ref 未就绪时重试最多 80 次，不再监听共享 context。
- 语言切换即可生效；555 passed。

## v0.28.9

### 语言可随时切换

- 首次选择只作为默认值，不再固化：QAM 主页和设置页都有 Language 区。
- 切换中文/English 后立即翻译或恢复当前 DOM，无需重开插件。
- 游戏标题不参与翻译；Toast/Settings 等 UI 继续翻译。
- 555 passed。

## v0.28.8

### 游戏名/Toast/语言按钮细节

- 英文层不再翻译游戏标题：卡片、Hero、详情标题加 `data-fdc-i18n-skip`。
- `toaster.toast` 包装 title/body，检查更新/下载更新等弹窗英文化。
- 语言按钮 flex 等分，与下方游戏库同宽对齐。
- 新增分类/网盘来源动态词表。
- 555 passed。

## v0.28.7

### 语言按钮与游戏库对齐

- 中文/English 两个 Decky 默认 160px 按钮总宽 328px，超出 300px 内容区。
- 改为 flex 等分、`minWidth:0`，与下方「游戏库」按钮同宽对齐。
- 去掉 i18n 临时诊断属性。
- 555 passed。

## v0.28.6

### i18n observer 诊断标记

- 增加 `data-fdc-i18n-observer` / `data-fdc-i18n-error` 诊断属性。
- root ref 未就绪时重试 40 次，避免挂载时序导致 observer 未启动。
- 555 passed。

## v0.28.5

### 跨 realm 扫描修复

- 共享 context 与 QAM document 属于不同 realm，`root instanceof Element` 为 false，`scan()` 误把 body 当 Document 返回。
- 改用 `root.nodeType` 判断，继续用 ownerDocument/defaultView。
- 555 passed。

## v0.28.4

### 跨文档 i18n（共享 context）

- Decky 组件在共享 JS context 执行，QAM DOM 属于另一个 document；全局 `document.createTreeWalker`/`MutationObserver` 会跨文档失效。
- 改用根节点 `ownerDocument` + `defaultView` 创建 TreeWalker/MutationObserver/timer。
- 保留组件挂载时通过 root ref 启动。
- 555 passed。

## v0.28.3

### 英文 observer 绑定到实际 UI 文档

- Decky 模块与 QAM 文档可能不是同一个 document；模块级启动 observer 监听错文档。
- `useI18nRoot(ref)` 改为在 Content/Settings/Library/Detail 组件挂载后，从真实根节点 `ownerDocument` 启动 observer。
- 语言切换扫描所有已挂载插件文档；补上 Content 根 ref。
- 555 passed。

## v0.28.2

### 英文翻译生命周期修复

- 真机选中 English 后界面仍为中文：语言 key 正确、DOM 有 `data-fdc-i18n`，但翻译 observer 没在 QAM 文档运行。
- 翻译 observer 从模块加载时启动改为组件挂载时启动（`useI18nRoot`）。
- Content / SettingsPage / LibraryPage / GameDetailModal 各自在目标文档启动 observer。
- 保留 434 条词表与动态短语翻译；555 passed。

## v0.28.1

### 英文翻译完整覆盖

- 修复英文不起作用：源码大部分中文是 `\uXXXX` 转义，第一版词表只提取了直接中文字符。
- 重新解码源码字符串，新增 199 条真实 UI 词；总词表 434 条。
- 动态登录状态/括号/数量/剩余容量等增加正则和短语兜底。
- 热注入验证：QAM 登录状态、Game Library、Settings 全部英文。
- 555 passed。

## v0.28.0

### 双语界面 / 首次语言选择

- 首次打开 QAM 插件先显示语言选择：中文 / English。
- 选择结果写入 `localStorage` 的 `freedeckcy.language`，之后自动使用。
- QAM 主页新增语言切换入口，可随时切回中文/英文。
- 英文通过全局翻译层覆盖 QAM、设置页、原生游戏库、详情弹窗、按钮、占位符和标题；支持动态数量/状态文案。
- 新增 `src/i18n.ts`（语言状态/DOM 翻译）与 `src/i18n.en.ts`（235 条英文词表）。
- 555 passed。

## v0.27.20

### 最左卡片焦点环完整显示（真机热注入确认）

- 真机 CEF：聚焦最左卡时 `scrollLeft=12`，卡片到 `x=14`，2px 焦点环被货架裁掉。
- 货架取消 `scroll-snap-type`，增加 `overflow-anchor:none`、左右 16px 内边距。
- 卡片聚焦改为自定义“最近可见”横向滚动，取消 `inline:"center"`。
- 实测：卡片 x=30、scrollLeft=0，左焦点环 x=28，完整可见。
- 包含更新按钮对齐、搜索栏、白条、卡片安全区修复；555 passed。

## v0.27.19

### 最左/最右卡片焦点环完整显示

- 真机 CEF 测到聚焦最左卡片时货架 `scrollLeft=8`，卡片贴到 `x=14`，2px 焦点环左侧被裁。
- 卡片聚焦改为自定义水平滚动：只在超出货架可视区时按 14px 边距滚动。
- 取消 `inline:"center"`，避免第一张卡被强制居中导致过滚。
- 货架/网格左右内边距改为 12px。
- 555 passed。

## v0.27.18

### 聚焦卡片顶部蓝框完整显示

- 真机 CEF 测到焦点卡 `outline:2px`，货架 `overflow:auto` + `padding-top:3px` 把顶部蓝框裁掉 1–2px。
- 货架顶部内边距改为 10px，网格同步改为 10px。
- 结合卡片 `onGamepadFocus` 自动滚动和 `scroll-margin-top:84px`。
- 555 passed。

## v0.27.17

### 游戏库聚焦卡片自动滚动

- 真机 CEF 截图确认：聚焦卡片本身可见，但横向货架不会随焦点右移，边缘卡片被裁。
- 卡片增加 `onGamepadFocus`，聚焦时 `scrollIntoView({ inline: "center", block: "nearest" })`。
- 卡片增加 `scroll-margin-top:84px`，顶部蓝条/封面不被状态栏遮罩截断。
- 包含 v0.27.16 更新按钮对齐/左右导航；555 passed。

## v0.27.16

### 插件更新按钮对齐/左右导航

- 真机 CEF 发现「检查更新/下载更新包」用 Decky ButtonItem，各自包 Panel，纵向差 3px。
- 改为独立 DialogButton + `Focusable flow-children="row"`，两按钮同高同排。
- 左右键可在两个按钮之间切换。
- 包含 v0.27.15 搜索栏/白条/卡片顶部安全区修复；555 passed。

## v0.27.15

### 搜索栏对齐、分类白条、卡片顶部裁切

- 搜索框改为 placeholder，搜索/筛选按钮与输入框居中对齐。
- 隐藏横向货架默认滚动条（白条）。
- 增加 `scroll-padding-top: 84px` 和卡片 `scroll-margin-top: 84px`。
- 手柄聚焦卡片时自动滚动，卡片顶部蓝条/封面不会被 60px 固定遮罩截断。
- 555 passed。

## v0.27.14

### 搜索栏对齐 + 分类白条修复

- 搜索框去掉上方 label，改为 placeholder，避免 TextField 额外高度。
- 搜索/筛选按钮与输入框同高、居中对齐。
- 隐藏每个分类横向货架的 Steam 默认滚动条（白条）。
- 主列表滚动条改为深色细条。
- 555 passed。

## v0.27.13

### Steam Deck 手柄/触控板全面适配

- D-pad/左摇杆：所有横向区域使用 `flow-children="row"`，详情操作栏/筛选/顶栏/网格可左右移动。
- A：选择当前焦点控件。
- B：关闭详情/游戏库（根 Focusable 绑定 onCancel）。
- L1/R1：切换「游戏库 / 已安装」。
- L2/R2：翻页滚动游戏库。
- D-pad 上下：自动滚动长列表。
- 触控板/触摸：根列表纵向滚动、横向货架横向滚动、按钮 cursor:pointer。
- 详情弹窗同样支持方向滚动和 B 退出。
- 555 passed。

## v0.27.12

### 手柄左右导航 + B 键退出

- 真机 CEF 方向键实测：焦点在「安装」时右键/左键不移动，下键才到「退出」。
- 根因：横向控件放在普通 div 中，Steam 只按纵向导航。
- 所有横向区域改为 `DFL.Focusable flow-children="row"`：
  - 顶部工具栏/页签
  - 搜索行
  - 筛选行
  - Hero 操作
  - 游戏网格/横向货架
  - 详情下载源/操作栏
- 详情根节点 `flow-children="column"`，并绑定 `onCancel`，B 键可退出。
- 555 passed。

## v0.27.11

### 下载源框完整显示

- 真机 CEF 量到下载源框底部比滚动区多 10px，被操作栏截断。
- 详情高度上限从 `calc(100vh - 170px)` 放宽到 `calc(100vh - 150px)`。
- 下载源框圆角/底部完整可见，安装/退出仍固定可见。
- 555 passed。

## v0.27.10

### 详情弹窗下移，避开 Steam 状态栏

- 真机 CEF 截图确认：详情弹窗本体仍从 y=0 开始，只是内容缩进，状态栏继续压在顶部。
- 弹窗本体增加 `margin-top: 40px`，整体下移到状态栏下方。
- 内容滚动区顶部 padding 从 40px 恢复为 14px。
- 详情高度改为 `calc(100vh - 170px)`，保证下移后仍完整可见。
- 555 passed。

## v0.27.9

### 详情页可视区与操作栏最终修复

- 真机热注入验证：详情内容、下载源、安装/退出全部可见。
- 滚动区顶部留出 Steam 状态栏安全区（40px）。
- 操作栏移出滚动区并提升 z-index，不再被背景层盖住。
- 短屏缩小海报/间距，详情一屏可读。
- 555 passed。

## v0.27.8

### 详情操作栏移出滚动区

- 真机确认 0.27.7 的 sticky 操作栏仍覆盖/裁切下载源。
- 详情结构改为：内容滚动区 + 独立固定操作栏。
- 操作栏不再随内容滚动，也不会盖住下载源卡片。
- 详情高度限制在 QAM 可视区；555 passed。

## v0.27.7

### 游戏详情页裁切修复

- 详情弹窗高度限制为 `calc(100vh - 150px)`，不再超出 QAM 可视区。
- 操作栏改为 sticky，安装/退出按钮始终可见。
- 打开详情时强制滚动回顶部，避免焦点把内容自动滚到中间。
- 短屏幕（max-height 600px）下缩小海报、隐藏说明文字，保证标题和操作可见。
- 包含 v0.27.6 筛选 chip 修复、v0.27.5 顶栏单行修复；555 passed。

## v0.27.6

### 筛选面板错位修复

- 真机 CEF 实测筛选面板高度 `1428px`。
- 原因是平台/分类/排序 chip 也继承 Decky `min-width:160px`，每项占一整行。
- chip 增加 `min-width:0`、固定内边距、不换行。
- 热注入验证：筛选面板高度 `1428px → 210px`。
- 包含 v0.27.5 顶栏单行修复；555 passed。

## v0.27.5

### 真机顶部工具栏单行修复

- 真机 CEF 注入验证：Decky 按钮默认 `min-width:160px`，把工具栏撑成两行。
- 顶部/搜索按钮增加 `min-width:0`，恢复真实内容宽度。
- 标题区改为 `flex:1 1 180px`。
- 实测 topbar 从 117px 两行恢复为 69px 单行。
- 555 passed。

## v0.27.4

### 修复天翼服务未初始化

- 设置保存的下载目录不可写（如 `/run/media/deck`）时，插件启动不再直接失败。
- 自动回退到内置硬盘 `~/Downloads` 并记录警告。
- `ensure_download_dir()` 会实际写探测，避免仅用 `makedirs` 判断可写。
- 新增回归测试；555 passed。

## v0.27.3

### 真机 QAM 布局修复

- 真机 CDP 测得 QAM viewport 为 `854×534`。
- 确认 `position: sticky; top: 60px` 在 QAM 滚动容器内把工具栏下推 60px，导致与搜索行重叠、上方大片空白。
- 顶部工具栏改为普通流式布局（`position: relative`），不再 sticky。
- 移除旧的 sticky 偏移，搜索/Hero 恢复正常流式排列。
- 554 passed。

## v0.27.2

### 游戏库顶部工具栏错位修复

- 工具栏按钮强制 `flex:0 0 auto`、`width:auto`、`white-space:nowrap`，不再被拉伸。
- 标题区 `flex:1 1 220px`，页签不换行。
- 工具栏和搜索行允许换行，窄 QAM 宽度下不再把按钮挤出屏幕。
- 搜索框 `flex:1 1 260px; width:0`，搜索/筛选按钮恢复可见。
- 554 passed。

## v0.27.1

### 游戏库错位修复

- 恢复 Deck 顶部/底部安全区：72px / 160px，固定遮挡条 60px / 72px。
- 顶部工具栏 sticky 偏移修正到 60px。
- 移除卡片 `content-visibility` 造成的布局跳动。
- 卡片与网格增加 `min-width:0`、`align-items:start`，避免撑宽/错列。
- 详情页最大宽度收到 760px，避免 QAM 弹层裁切。
- 554 passed。

## v0.27.0

### 游戏库全面改版（三阶段）

- 第一阶段：
  - 响应式封面网格（auto-fill，适配全屏/QAM 宽度）
  - 重做游戏卡片：2:3 封面、独立标题区、来源角标、已安装角标
  - 骨架屏、封面渐变占位、懒加载
- 第二阶段：
  - Hero 推荐区（最近更新/封面背景）
  - 顶部工具栏合并：返回/Steam 库、标题、页签、搜索、筛选、刷新
  - 平台/分类/排序收进可折叠筛选面板
  - 分类货架加大卡片、横向滚动
  - 详情页改为大幅海报 + 背景 + 下载源卡片
- 第三阶段：
  - 已安装游戏改卡片网格（封面/时长/目录/卸载）
  - 焦点外发光/缩放动效
  - `content-visibility`、分页加载、图片懒加载
- 保留单/双网盘选择、安装、已安装管理全部逻辑。
- 测试 554 passed。

## v0.26.51

### 取消 QAM 标识

- 移除主面板「QAM 原生 UI v...」标识。
- 移除游戏库标题下「原生 UI · v...」标识。
- 界面不再显示构建版本/QAM 字样，版本仍可在诊断和包信息中查看。
- 测试 554 passed。

## v0.26.50

### 安装目录增加内置硬盘

- 设置 → 路径 → 安装目录新增「安装到 内置硬盘」按钮。
- 内置安装目录固定为 `~/Games/freedeckCY`。
- 安装目录与下载目录都可以在内置硬盘、SD 卡、外置存储之间切换。
- 测试 554 passed。

## v0.26.49

### 下载目录增加内置硬盘

- 设置 → 路径 → 下载目录新增「下载到 内置硬盘」按钮。
- 内置硬盘下载目录固定为 `~/Downloads`。
- 内置硬盘选项始终显示，不再只显示 SD/外置存储。
- 测试 553 passed。

## v0.26.48

### 百度登录链路检查与增强

- 扫码登录成功后保留 `BAIDUID/BAIDUID_BFESS` 等会话 Cookie，降低后续分享风控概率。
- `qrbdusslogin` 未返回 BDUSS 时，错误信息附带 errno。
- 扫码获取/轮询实时接口验证通过。
- 百度分享转存/下载链路与 freedeck-go 对照检查。
- 测试 552 passed。

## v0.26.47

### 单网盘条目与卡片来源提示

- 明确支持只有天翼或只有百度的单网盘目录条目，不要求双网盘。
- 双网盘才合并显示下载源选择；单网盘直接使用对应来源。
- 游戏卡片副标题显示来源：`大小 · 天翼云盘 / 百度网盘`。
- 新增单百度条目测试；552 passed。

## v0.26.46

### 双网盘游戏选择下载源

- 目录记录新增 `server` / `provider` 字段。
- 同一标题、同一平台、不同网盘的条目合并为一个游戏。
- 游戏详情页显示「下载源」：
  - 天翼云盘
  - 百度网盘
  - 用户选择后按对应 game_id 生成安装计划。
- 修复 `game_catalog.py` 百度链接校验缺少 `urlparse`，导致百度目录条目被误判无效。
- 新增双网盘/同网盘重复条目测试；551 passed。

## v0.26.45

### 更新包固定下载到内置硬盘

- 插件更新包固定保存到本机 `~/Downloads`。
- 不再跟随 SD 卡/外置存储的下载目录设置。
- 游戏本体的下载目录不变。
- 新增下载目录测试；测试 549 passed。

## v0.26.44

### 修复手动检查更新被缓存

- 手动点「检查更新」强制绕过缓存。
- 自动检查缓存从 1 小时缩短到 2 分钟。
- 更新检查优先自有服务器，服务器不可用才回退 GitHub。
- 测试 548 passed。

## v0.26.43

### P0 工程健康

- 新增前端 hooks 依赖作用域检查 `scripts/check-ui-scope.mjs`：
  - 检查 useMemo/useCallback/useEffect 依赖数组中的未定义标识符
  - CI UI job 与 `make check-ui` 执行
  - 防止再次出现 `batchBusy is not defined`
- 拆分 `tianyi_service.py` 第一块：更新检查/下载流程迁移到 `py_modules/update_flow.py` 的 `UpdateFlowMixin`。
- 新增更新流程契约测试；测试 548 passed。

## v0.26.42

### 从自有服务器检查插件更新

- 更新检查优先请求目录服务器：
  - `GET /api/update/latest`
  - `GET /api/update/latest.json.sig`
- 使用现有 Ed25519 公钥验签更新清单。
- 更新包从服务器 `/api/update/asset/...` 下载并校验 SHA256。
- 自有服务器不可用时回退 GitHub Release。
- 需要 Web 系统 1.3.0+ 并在后台发布更新清单。
- 测试 546 passed。

## v0.26.41

### GitHub 更新证书降级

- 更新检查先用内置 CA 校验证书。
- 仅当证书链失败时，对 GitHub API/Release 下载降级一次。
- 降级会写入 `tls_insecure`，设置页显示“TLS 证书校验失败，已降级”。
- 连接超时/HTTP 错误不降级。
- 其他请求继续强制证书校验。
- 测试 546 passed。

## v0.26.40

### 修复内置 CA 未生效

- 内置 `cacert.pem` 改为最高优先级，避免 Decky 的 `SSL_CERT_FILE` 指向不完整 CA。
- 百度/二维码/更新检查共用同一优先级。
- 新增“环境变量指向坏 CA 时仍使用内置 CA”测试；测试 546 passed。

## v0.26.39

### 内置服务器地址但不显示

- 内置目录服务器地址改为编码存放，设置页不回显。
- 用户留空时后台自动使用内置地址。
- 用户手动填写 `catalog_url` 后覆盖内置地址。
- 清空后恢复内置地址。
- 测试 545 passed。

## v0.26.38

### 修复插件更新证书错误

- 内置 `cacert.pem` CA bundle，兼容 Decky Python 缺少系统 CA 的环境。
- 更新检查、Release SHA256 下载统一使用 `build_tls_context()`。
- 修复：
  `CERTIFICATE_VERIFY_FAILED unable to get local issuer certificate`
- 新增 CA bundle 测试；测试 544 passed。

## v0.26.37

### CI 修复

- `@decky/ui` 恢复 4.11.0，与 pnpm-lock.yaml 保持一致。
- 修复 v0.26.36 CI `ERR_PNPM_OUTDATED_LOCKFILE`。
- 其余功能与 v0.26.36 相同。

## v0.26.36

### 修复百度扫码后无法登录

- 轮询先判断 `channel_v.status`：
  - `status=1` 只表示已扫码，不再提前换 BDUSS；
  - `status=0` 才算手机确认。
- `qrbdusslogin` 响应同时从 JSON `data.session` 和 `Set-Cookie` 读取 `BDUSS/STOKEN/PTOKEN`。
- auth hop 补充 `BDUSS` Cookie，确保拿到 pan.baidu.com 的 `STOKEN`。
- 新增扫码状态回归测试；测试 543 passed。

## v0.26.35

### 移除内置服务器地址

- 插件不再内置真实服务器地址。
- 目录地址改为在 设置 → 路径 → 游戏目录 中填写。
- `FREEDECKCY_CATALOG_CSV_URL` 仍可作为无头环境覆盖。
- 客户端会保留已保存的 `catalog_url`；没有配置时跳过自动检查。

### 恢复设置面板

- 重新加回百度登录健康检查、插件内更新入口。
- 修复设置页 `batchBusy is not defined` 后，面板依赖仅引用 SettingsPage 变量。
- 测试 541 passed。

## v0.26.34

### 恢复百度健康检查与插件更新面板

- 设置页 ReferenceError 修复后，重新加回：
  - 百度登录健康检查
  - 插件内更新
- 新增 state/useCallback 只加入 SettingsPage 自己的依赖数组，避免再次混入 Content 变量。
- 测试 541 passed。

## v0.26.33

### 修复设置页 ReferenceError

- 修复 `SettingsPage` 的 tabs useMemo 依赖数组误混入 Content 变量：
  `batchBusy` / `speedDraft` / `onPauseAllTasks` / `onResumeAllTasks` / `onApplySpeedLimit`
- 该问题导致打开设置页报：
  `ReferenceError: batchBusy is not defined`
- 恢复正常 SettingsPage 路由，移除诊断 ErrorBoundary。
- 测试 541 passed。

## v0.26.32

### 设置页错误边界

- 恢复真实 SettingsPage 路由。
- 外层增加 React ErrorBoundary：
  - 捕获渲染错误
  - 在设置页直接显示 error.message / stack
  - 不再只显示 Decky Shared SteamUI 通用错误
- 用于精确定位设置页崩溃组件。

## v0.26.31

### 设置页最小诊断

- 设置路由临时替换为一行纯文本 `freedeckCY settings diagnostic`。
- 用于判断崩溃来自 SettingsPage 内部，还是插件路由/注入。
- 其他路由与功能保留。

## v0.26.30

### Decky 3.3.1 兼容性测试

- 设置页保持 v0.26.29 的 v0.26.25 结构。
- `@decky/ui` 从 4.11.0 升级到 4.16.5 重建。
- 用于验证 Decky/SteamUI 新版本兼容性。

## v0.26.29

### 设置页完全回退验证

- 完整删除 v0.26.26/27 新增的设置页 state/useCallback，而不只是隐藏 UI。
- 设置页 Hook 结构恢复为 v0.26.25。
- 百度健康检查、插件更新后端逻辑保留。
- 用于确认设置页 React 异常是否由新增 Hook 引起。

## v0.26.28

### 设置页稳定模式

- 临时隐藏 v0.26.26/27 新增的「百度登录检查」和「插件更新」设置面板。
- 后端健康检查/更新下载仍保留，待定位设置页 React 渲染异常后重新接入 UI。
- 用于验证设置页崩溃是否由新增面板引起。

## v0.26.27

### 插件内更新

- 设置 → 诊断新增「插件更新」：
  - 检查 GitHub 最新 Release
  - 显示当前/最新版本
  - 下载并校验当前架构的更新包
- 更新包支持 GitHub API digest 或 Release `.sha256` 校验；缺少校验值拒绝下载。
- 下载到下载目录，不自动覆盖运行中的插件；按提示用 Decky「从文件安装插件」升级。
- 测试 541 passed。

## v0.26.26

### 百度登录健康检查

- 设置 → 百度网盘新增「检查登录状态」。
- 检查 BDUSS、STOKEN、账号信息、bdstoken、`/FreedeckTmp` 访问。
- 明确提示：
  - 登录已失效 → 重新扫码
  - 缺少 STOKEN → 重新扫码补齐
  - 转存目录未创建 → 首次下载会自动创建
- 检查结果逐项显示状态，不泄露 Cookie。
- 测试 541 passed。

## v0.26.25

### 百度网盘对齐 freedeck-go

- 打开分享前先 `share/verify`，用 `BDCLND` cookie 打开分享页；提取码分享更稳定。
- 根目录与子目录都分页（100/页），修复模拟器合集只取第一页导致文件缺失。
- 转存前创建 `/FreedeckTmp`，使用 `ondup=overwrite`，并补充 `channel/web/clienttype` 参数。
- 转存目标路径优先由文件名推导，异步 task 不返回 `to` 时不再失败。
- 安装成功后删除 `/FreedeckTmp` 临时文件（网页百度和 OpenAPI 都清理）。
- 扫码登录参数对齐 netdisk；登录后补调 passport auth 获取 pan 侧 STOKEN。
- 测试 540 passed。

## v0.26.24

### 目录签名 / 更新提醒 / 免重启尝试

- 目录 CSV 增加 Ed25519 验签：
  - 下载 `catalog.csv.sig` 并用内置公钥校验
  - 签名缺失或校验失败 → 保留本地目录
- Web 1.2.0 起自动生成签名；审核通过/上传目录后重新签名。
- 目录自动更新后，QAM 弹窗提示新增游戏，并清除提示状态。
- Steam 快捷方式安装后新增「免重启刷新」按钮：
  - 尝试调用 `SteamClient.Apps.Refresh/RefreshApps/RefreshLibrary`
  - 不支持时提示手动重启，保留原重启按钮
- 测试 540 passed。

## v0.26.23

### 内置目录服务器

- 插件内置默认目录地址：
  `https://你的目录服务器/catalog.csv`
- 启动时自动检查该地址，有更新才下载，失败回退本地 CSV。
- 设置页 `catalog_url` 为空时显示内置地址；仍可手动覆盖。
- 最近更新 shelf、新增提示继续生效。

### 验证

- 539 passed；QAM 构建通过。

## v0.26.22

### Web 服务器目录自动读取

- `catalog_url` 配置后，插件启动时后台自动请求服务器 CSV：
  - 304 或 SHA256 相同 → 不写入
  - 有更新 → 校验、原子替换、重新加载目录
  - 失败只记日志，不阻塞插件启动
- 保留设置页「检查并更新游戏列表」和启动时自动检查两种方式。
- 自动更新仍写入 `catalog.csv.meta.json`，最近更新 shelf 可显示新增游戏。

### 验证

- 539 passed；QAM 构建通过。

## v0.26.21

### 可选启动文件

- 目录 CSV 新增可选列 `executable_name`（相对安装根目录）。
- `GameCatalogEntry` / 任务记录保存启动文件；兼容旧 CSV 和旧 state.json。
- 安装/扫描已安装时优先使用声明的启动文件，找不到再按 `openpath` 和自动扫描。
- Web 提交系统 1.1.0 表单新增「启动文件（可选）」；审核通过后写入 CSV。
- 旧 Web 目录 CSV 在合并时自动补 `executable_name` 列。

### 验证

- 539 passed；QAM 构建通过。

## v0.26.20

### 目录新增提醒 / 最近更新

- 检查目录更新时对比本地 CSV 与服务器 CSV 的 `game_id`，记录新增游戏。
- 更新成功提示新增数量。
- 游戏库顶部增加「最近更新」shelf，显示新增游戏封面。
- 更新元数据写入 `catalog.csv.meta.json`，重复检查不会清空最近新增。

### 封面本地代理缓存

- 新增 `/api/tianyi/cover-image`：
  - 仅允许 Steam/封面 CDN 域名
  - 磁盘缓存 30 天
  - 8MB 大小限制、禁止重定向
- QAM 封面优先走本地缓存，失败自动回退直连 CDN。

### 下载批量管理

- 下载列表顶部新增「全部暂停 / 全部继续」。
- 新增全局下载限速（KB/s，0 不限），写入设置并持久化。
- 批量操作走 aria2 `pauseAll` / `unpauseAll` / `changeGlobalOption`。

### 验证

- 537 passed；QAM 构建通过。

## v0.26.19

### 游戏库性能与手柄反馈

- 首页从 60 条降到 30 条，减少首屏封面并发加载。
- 封面缩略图改用 1x `library_600x900.jpg`，前端去掉 `_2x`，图片加 `loading="lazy"`。
- 卡片增加聚焦高亮（蓝色描边 + 亮度）。
- 焦点移动到卡片时，底部显示当前选中游戏信息条：
  标题、平台、大小、`A 选择 / B 返回`。
- 修复 v0.26.18 工作区源码异常，功能已从安装包构建产物恢复并重新构建。

### 验证

- 533 passed；QAM 构建通过。

## v0.26.18

### 目录增量检查

- 设置页从「更新游戏列表」改为「检查并更新游戏列表」。
- 下载前带 `If-None-Match` / `If-Modified-Since`：
  - 服务器 304 → 已是最新，不写入
  - 服务器 200 但 SHA256 与本地相同 → 已是最新，不写入
  - 内容变化 → 校验后原子替换本地 CSV 并重载
- 本地保存 `catalog.csv.meta.json`（ETag/Last-Modified/SHA256/更新时间）。
- Web 系统新增 `/api/catalog/meta`，返回行数/SHA256/最后更新时间。
- UI 区分「已更新」和「已是最新」。

### 验证

- 533 passed；QAM 构建通过。

## v0.26.17

### 变更

- Web 提交系统移出插件仓库，改为独立项目 `freedeck-submit-web`；
  插件包/插件仓库不再包含 Web 代码，只保留 `catalog_url` 设置和 CSV 下载。
- 插件测试回落到 531 passed（Web 核心测试随独立项目迁移）。

## v0.26.16

### 独立 Web 提交系统 + 自定义目录服务器

- 新增 `web-submit/`：FastAPI + SQLite 的独立提交/审核系统。
  - 玩家网页填表提交，后台待审核
  - 管理员 `/admin` token 登录，通过后原子追加服务器 `catalog.csv`
  - 公开 `/catalog.csv` 供插件下载
  - Dockerfile / docker-compose / Nginx 示例 / 限流 / 同源检查 / 审计数据
- 插件设置新增 `catalog_url`：填写自己服务器的 `/catalog.csv` 地址；
  「更新游戏列表」从该地址下载、校验、原子替换本地 CSV 并立即重载。
- 服务器 CSV 成为唯一源；不再默认读取远程 JSON。
- 保留 GitHub Issue `auto-merge` 即时/每 6 小时定时合并，作为另一种维护方式。

### 验证

- 534 passed；QAM 构建通过；Web 端提交流程测试通过。

## v0.26.15

### 服务器 CSV 游戏目录 + 定时自动合并

- **服务器 CSV 为唯一源**：`defaults/tianyi_catalog/freedeckcy_catalog.csv` 由仓库维护；
  玩家不再启动时自动联网，也不会读取远程 JSON。
- **设置页「更新游戏列表」**：下载服务器最新 CSV → 校验字段/行数 → 原子写入
  `~/.local/share/freedeckCY/tianyi/catalog.csv` → 立即重新加载；失败保留旧文件。
  本地下载的 CSV 优先于包内 CSV。
- **Issue 自动合并**：维护者添加 `auto-merge` 标签后 Action 立即合并；新增每 6 小时
  定时任务扫描带该标签的开放 Issue，自动解析/校验/合并 CSV、评论并关闭。
- 新增 `scripts/issue_to_submission.py`、`merge_approved_issues.py`；
  CI 继续校验 submissions 与目录 CSV。
- 远程 JSON 仍作为可选 `FREEDECKCY_CATALOG_JSON` 兼容能力保留，但默认关闭。

### 验证

- 531 passed；QAM 构建通过。

## v0.26.13

### 游戏库改版（参考 0.6）

- 顶部改为紧凑搜索 + 平台 chips + 分类 chips + 排序 chips，去掉占半屏的三个下拉框。
- 默认首页按分类生成横向 shelf（最多 8 个分类 + 其他），每行左右滚动。
- 搜索/平台/分类/排序激活时切换为 5 列网格。
- 分页改为「加载更多」，显示已加载/总数。
- 卡片补已安装角标；刷新回到第 1 页。
- 点击卡片仍先进入详情页，再安装/退出。

## v0.26.12

### 变更

- **游戏详情页**：参考 0.6，点击游戏卡片不再直接生成安装计划，而是先打开详情
  Modal（封面、中英文标题、平台、大小、分类），底部「安装 / 退出」。
  点「安装」后才进入原有确认与下载流程。
- 已安装游戏在详情页显示角标，安装按钮禁用。

## v0.26.11

### 修复

- **下载列表无法移除**：`remove_task` 把任务标 `removed` 后，`_cleanup_tasks`
  仍按 7 天保留，导致列表永远不消失；现在立即从本地任务列表删除。
- `aria2.remove` 加 3 秒超时，RPC/DNS 异常也不会阻塞移除。
- 前端额外过滤 `removed` 任务，避免旧缓存残留。

## v0.26.10

### 审计修复

- **重启 Steam**：runuser 成功后立即返回，不再继续执行 sudo 造成双重启；
  root/非 root 路径统一总超时；前端超时 70s，避免后端 15s×2 被误判失败。
- **重复安装**：`complete` 但尚未安装完成的任务也视为活动安装，防止安装窗口内
  再建一份相同下载、误隔离 `.aria2`。
- **放弃重试**：`_give_up_post_process` 使用 `install_status=gave_up`，启动恢复
  只迁移旧版 `failed/pending`，不会每次重启重新解压。
- **换机恢复根**：`restore_roots` 不再把游戏安装/ROM/launcher 目录拼成存档根，
  标准模拟器目录优先；portable 子目录只用于模拟器 AppDir。
- **3DS CIA**：按 3dbrew 规范逐段 64 字节对齐，meta 在 content 之后，
  NCCH magic 在 +0x100；修正测试 fixture。
- **CIA 安装**：改用 `QT_QPA_PLATFORM=offscreen`，避免 Decky 后端无 DISPLAY 时 Qt 退出。
- **重启提示**：「稍后」等待后端清除成功再隐藏；过滤旧轮询响应回弹；请求失败保留横幅。
- **入口冒烟**：新增 `tests/test_plugin_import.py`，防止 runtime_user 等模块漏提交/漏打包。

### 验证

- 526 passed；QAM 构建通过。

## v0.26.9

### 修复

- **自动重启 Steam**：Decky 后端常以 root 运行，原 `systemctl --user` 连到 root bus
  必然失败。新增 `runtime_user` 解析真实桌面用户；root 时通过 `runuser -u deck`
  （或 `sudo -u deck`）带 `XDG_RUNTIME_DIR`/`DBUS_SESSION_BUS_ADDRESS` 重启
  `steam-launcher.service`，失败再回退 `SteamClient.User.StartRestart`。
- **QAM 渲染崩溃**：v0.26.8 已修复 hooks 顺序；本版继续保留。
- 返回栏固定为普通内容行，重启提示为内联横幅。

## v0.26.8

### 修复

- **QAM 打开报错 “An error occurred while rendering”**：`dismissSteamRestart` /
  `restartSteamNow` 两个 useCallback 原本放在 `if (loading) return` 之后，
  加载完成后 hooks 数量变化导致 React 崩溃；已移到 early return 之前。
- 返回栏改为普通内容行（v0.26.7）；重启提示为内联横幅（v0.26.6）。

## v0.26.7

### 修复

- **返回栏位置**：彻底取消 sticky/fixed 浮动，返回 / Steam 库 / 刷新改为页面内容顶部
  的普通行，随内容滚动；不会再停在卡片中间。
- 去掉下方重复的返回/刷新按钮，只保留「游戏库 / 已安装」页签。
- 顶部/底部遮罩与 72px 安全区保留。

## v0.26.6

### 修复

- **重启提示改为 QAM 内联横幅**：不再用阻塞式 ConfirmModal，避免弹窗关不掉时
  无法进入设置；横幅提供「现在重启 / 稍后」，稍后立即清除后端 pending。
- **自动重启**：后端优先 `systemctl --user restart steam-launcher.service`，
  失败再回退 `SteamClient.User.StartRestart`，都失败才提示手动重启。
- 返回栏固定 `top: 64px`。

## v0.26.5

### 修复

- **安装完成重启 Steam**：优先调用后端 `systemctl --user restart steam-launcher.service`
  （SteamOS 用户会话），失败再回退 `SteamClient.User.StartRestart`；不再出现“点了没反应”。
- **「稍后」一直弹窗**：「现在重启 / 稍后 / 关闭」都会调用 `clear_steam_restart_pending`
  清除后端 pending，弹窗只出现一次；关闭按钮也生效。
- 返回栏固定 `top: 64px`，不随滚动跑到卡片中间。

## v0.26.4

### 修复

- **返回栏位置**：全屏库页工具栏从 `sticky` 改为 `position: fixed; top: 64px`，
  不再随滚动停在卡片中间；顶部 60px/底部 72px 遮罩继续挡住 Steam 状态栏/菜单栏。

- 其余同 v0.26.3：自动解压入库、.aria2 残留隔离/自动重试、安装完成重启提示、
  0.6 风格卡片、B 键 onCancel、诊断任务详情、aarch64 QEMU CI。

## v0.26.3（2026-11-17）

### 修复

- **下载完成不自动解压入库**：后台维护在 aria2 同步超时/失败时不再提前 return；
  继续扫描 complete 任务并调度后处理，文件大小已匹配时直接判定完成；
  启动时恢复旧版本“post_processed=True 但安装失败”的卡死任务。
- **返回/Steam 库/刷新按钮不灵敏**：全屏库页顶部固定 72px、底部 160px；
  sticky 顶栏停在 64px，避开 Steam 顶栏/底栏；加大按钮点击区、包 Focusable、
  onClose 失败时回退 Navigation.NavigateBack。
- **诊断 TLS**：自检复用 tianyi_client 的 build_tls_context，支持
  FREEDECKCY_TLS_CA_FILE/SSL_CERT_FILE；日志空异常至少记录类型。
- **安装诊断**：诊断包增加最近任务详情；自检把“安装失败/待安装”单独标 warn；
  安装失败写入日志，便于定位 SD 路径/解压/空间问题。
- **B 键返回**：库页根 Focusable 绑定 onCancel，B 键可关闭全屏库弹层。
- **安装完成重启提示**：Steam 快捷方式写入后，QAM 弹出「重启 Steam / 稍后」；
  现在重启调用 `SteamClient.User.StartRestart(false)`，不可用时提示手动重启。
- **下载完成调度**：维护 tick 在 aria2 同步前就先调度已完成的安装。
- **残留 .aria2 控制文件**：等待释放从 8s 提高到 30s；文件大小已完整时隔离残留
  `.aria2` 后继续安装；仍不完整则自动退避重试，不再直接判失败。
- **面板刷新锁**：刷新锁被安装准备占用时直接使用缓存，不再每 3 秒 TimeoutError。
- **游戏库展示**：原生库改为 0.6 风格 133×200 封面卡片、5 列、每页 30。
- **arm64 CI**：新增 QEMU aarch64 runtime smoke。

### 验证

- 522 passed；QAM 构建通过。

## v0.26.2

### 多智能体集中修复

- **后端**：分卷组 lead 优先主卷并保留 `bundled` 语义；安装收尾异常不再错误标记 `post_processed`；
  自动重试最多 5 次后转终态；7 天清理不再删除“已下完未安装”的任务；
  面板只读刷新不再裁掉 installed 记录；卸载与安装收尾竞态；HTTP 错误 message 脱敏；
  跨站 GET 副作用拒绝；Origin 端口随服务端口重置；并发 start_server 单实例；
  日志 `O_NOFOLLOW`、aria2 runtime meta 0600 原子写。
- **模拟器/存档**：3DS sysdata 临时目录/`azahar-emu` 路径/`nand+sdmc` 布局修复；
  `.cia` title-id 与按 title 存档；PS1 `.iso/.pbp`、单组回退、已有 m3u 优先；
  GBA 嵌套 ROM 目录不再当存档；PSP/PS3/3DS 跨设备恢复目录层；
  模拟器缓存完整性、Content-Length、原子解包、Flatpak 非交互。
- **前端**：设置页漏依赖、百度扫码状态、全局 busy 超时；原生库请求序号/搜索回车/卸载锁；
  “Steam 库”兜底；网页库 API 错误、安装卡死、焦点/回车、登录态与备份入口。
- **网盘/提交/打包**：百度 QR 错误脱敏/Cookie 回退/超时状态；OpenAPI 双层脱敏；
  分享码归一、pwd 覆盖、openpath/公式校验；Android 存储别名；
  runtime 损坏自愈、`--verify-only`/`--self-test`/manifest；package 全架构检查与自动 sha256。
- **测试**：新增 `tests/sim/` 全模拟与 `tests/test_backend_fixes.py`；385 → 518。

### 已知限制

- 3DS CIA 自动安装后仍无直接 Steam 快捷方式，从 Azahar 列表启动。
- SteamOS/DroidDeck 真机、CIA 启动、百度真实扫码仍需验收。
- docs 部分历史行号/旧路径可能滞后，后续统一校准。

## v0.26.1

### 新增

- **3DS `.cia` 自动安装**：没有可启动 ROM 时，先部署 system files，再调用 Azahar
  `--install <cia>`；成功提示从 Azahar 列表启动，失败返回具体输出。不再只提示用户手动安装。
- **旧云存档备份迁移**：后台维护把存档树里的旧 `.freedeckcy-bak-*` 移到
  `~/.local/share/freedeckCY/backups/legacy/`，中央备份保留最近 10 份；
  `cloud-save-*` 清理不会误删 `legacy/`。
- **旧 manifest 完全无目录结构兼容**：`archive_rel_path` 缺失时按 `entry_name`
  或在归档根内容上重建条目目录层，避免旧包恢复丢条目。
- **运行时 Linux 冒烟**：新增 `scripts/verify_runtime.sh` 与 CI job，实际执行
  `7zz i` / `aria2c --version` / `node --version`。

### 修复

- **PS1 同名歧义**：标题支持 `中文/English` 多段匹配；完整 openpath、目录、标题三级判定；
  多个 m3u/分组仍不唯一时明确失败，不再注册错游戏。
- **后处理退避**：安装收尾失败按组退避（最长 5 分钟），不再每 8 秒重试刷日志。
- **安全**：日志轮转后仍 0600；Origin 只允许本插件监听端口；aria2 RPC 关闭
  `--rpc-allow-origin-all`；空目录不再 realpath 成 CWD。
- **提交校验**：百度 `/s/1...` 与 `?surl=...` 分享码归一，修复重复提交绕过。

### 变更

- CI UI 构建升级 Node 24；新增 Python 编译/shell 语法检查与运行时冒烟 job。
- 测试 377 → 385。

## v0.26.0

### 安全与稳定性

- **tar 解压安全**：拒绝绝对路径、`..`、符号链接/硬链接/设备文件；staging 全树复查，合并阶段拒绝 symlink，修复归档路径穿越与用户文件被移动。
- **运行时升级**：7-Zip 23.01 → 26.06（CVE-2024-11477 影响面）、Node 20.18.1 → 24.22.3 LTS；aria2/7z/node 全部二进制固定 SHA256，下载/已存在跳过时都校验；GitHub 下载 HTTP/2 失败回退 HTTP/1.1。
- **凭据与日志**：`/tmp/freedeckcy.log` 固定 0600；HTTP/OpenAPI 诊断递归脱敏；state.json 改为 0600 临时文件 + fsync + 原子替换，损坏文件备份后重建。
- **本地 API/校验**：目录 `openpath` 校验、CSV 公式注入校验；submission 同步；扫描 ROM 路径禁止越界。
- **诊断**：新增 QAM 设置「诊断」页（自检 + 导出诊断包），含目录/运行时/Steam/SD/网络/百度扫码/任务/日志；诊断包含 `self-check.json`。

### 安装 / 任务 / 云存档

- 修复设置页 `tabs` 漏依赖导致百度扫码/AppKey 输入冻结；扫码超时、TLS 证书回退、BAIDUID Cookie、轮询状态解析和过期提示。
- 修复模拟器记录持久化丢失 `platform/emulator/rom_path/launcher_path`。
- 修复 `proton_tool/cloud_save_*` 设置不生效、空目录被 realpath 成 CWD。
- 任务刷新/创建串行化，重复安装复用活动任务，多文件失败回滚 aria2，aria2 重建前终止旧进程。
- 恢复保留 PSP/PS3/3DS 目录层；备份移出存档树、排除旧备份、保留最近 10 份；源缺失/计划失败不再假成功或卡 running。
- 卸载与安装收尾共用安装锁。

### 模拟器 / PS1 / 3DS

- `find_rom_file` 支持 `strict` 与标题；PS1 按目录/游戏名分组，openpath 完整路径与标题唯一匹配，仍歧义则明确失败，不再注册错游戏。
- PS1 平铺多游戏独立 m3u、cue/chd 去重、嵌套碟目录自然排序。
- GBA 支持 ROM 同目录 `.sav`；3DS sysdata 保留目录树且不覆盖；`.cia` 不再当直接 ROM；NCCH title id；只上传 3DS `data/`。
- 模拟器下载 `.part` 原子落盘。

### 工程化

- 打包校验运行时 ELF 架构、排除 `dist/*.map`；CI 增加 Python 编译与 shell 语法检查。
- 测试 354 → 377。

## v0.25.0

### 修复

- **不再给 Steam 原有游戏加“日期/游戏时长/总时长”**：
  - Steam 库详情页的时长块只对 `FreedeckCY` 安装记录（`managed=true`）渲染；
  - 未匹配到插件记录时直接返回 `null`，不再显示“加载中/已玩时长/主线时长/总时长”；
  - 后端未匹配记录时不再查询 HowLongToBeat，也不返回时长字段；
  - 匹配顺序改为 **AppID 优先**，避免 Steam 原有游戏与插件游戏同名时误显示。

### 变更

- 测试 353 → 354（未托管游戏不查询 HLTB）。

## v0.24.0

### 修复

- **原生游戏库无法返回首页/桌面**：
  - 游戏库顶部新增固定「返回」「Steam 库」「刷新」按钮（sticky，滚动时仍可见）；
  - Modal 模式通过 `showModal(...).Close()` 关闭，路由模式通过 `Navigation.NavigateBack()`；
  - 「Steam 库」直接切回 Steam 库页，避免困在插件页面；
  - 页面内标题栏也保留「返回」。

### 变更

- 测试仍 353。

## v0.23.0

### 修复

- **游戏库仍打开网页**：QAM「游戏库」改为优先 `showModal(<LibraryPage />)` 原生弹层，
  不再先走 `Navigation.Navigate`；路由注册仍保留作全屏入口。页面顶部显示
  `原生 UI · v0.23.0`，主页显示 `QAM 原生 UI v0.23.0`，便于确认前端是否真的更新。
- **百度扫码点击没反应**：
  - 点击后立即 toast「正在获取百度二维码...」；
  - 前端 `withTimeout` 20s（轮询 15s），后端 `asyncio.wait_for(request_qr, 12s)`；
  - 超时返回明确错误，不再一直 busy/无反馈；
  - 后端记录 `Baidu QR start requested` / `Baidu QR ready sign_len=...` / 超时日志。

### 变更

- 测试仍 353。

## v0.22.0

### 新增

- **诊断自检**：QAM 设置新增「诊断」页。
  - 「运行自检」检查：插件版本、状态目录权限、下载/安装目录与剩余空间、
    aria2/7zz/node 可执行、Steam 快捷方式读取、SD/外置挂载、天翼云网络、
    百度扫码 `getqrcode`、任务/已安装、最近日志错误；
  - 每条返回 `ok/warn/fail/skip` + 具体原因 + 修复建议；
  - 「导出诊断包」写到下载目录，包含 `diagnostics.json`、`self-check.json`、
    `log-tail.txt`（最多 300 行），cookie/token 脱敏。
- HTTP `POST /api/tianyi/diagnostics/run`；main callable
  `run_tianyi_diagnostics` / `export_tianyi_diagnostics_file`。

### 变更

- 测试 352 → 353（诊断自检结构）。

## v0.21.0

### 变更

- **「扫描已安装」移到设置**：QAM 设置 → 安装 → 扫描已安装游戏；原生游戏库「已安装」页不再放扫描按钮。
- **扫描后自动补 Steam 库**：
  - 扫描目录匹配到游戏后，`list_all_shortcuts_sync()` 检查 Steam 里是否已有同名/同 exe 快捷方式；
  - 没有则自动创建 FreedeckCY 快捷方式（PC 自动找 `.exe`，优先 openpath；模拟器用已安装模拟器生成 wrapper，不自动下载）；
  - 对状态库已存在、但 `steam_app_id=0` 的旧记录也会补建；
  - 结果返回 `steam_added/steam_recovered_count`，设置页提示补建数量。
- 扫描仍以设置里的 `install_dir` 为根，一层子目录、目录名匹配标题。

### 变更

- 测试 351 → 352（扫描自动补 Steam 快捷方式）。

## v0.20.0

### 新增

- **Decky 原生游戏库（不再依赖网页）**：新增 `/freedeckcy/library` 路由，
  QAM 主页「游戏库」直接打开原生页面：
  - 游戏库：搜索、平台/分类/排序、分页、封面/标题/大小/分类展示，逐条安装；
  - 安装确认弹窗：下载/安装大小、目标目录、模拟器/BIOS 提示；
  - 已安装：启动、打开目录、卸载、扫描已安装；
  - 全部通过 Decky callable（`list_tianyi_catalog` / `prepare_tianyi_install` /
    `start_tianyi_install` / `list_tianyi_installed_games` / `launch/open/uninstall`）
    调用，不经过本地 HTTP 网页，也不受网页 CORS/浏览器限制。
- 扫描仍以设置里的「安装目录」为根目录；只扫一层、目录名需匹配标题。

### 变更

- QAM 主页「游戏库」按钮改为 `Navigation.Navigate("/freedeckcy/library")`；
  原本地网页库保留为备用，但不再是默认入口。
- 测试仍 351（新增为前端构建验证）。

## v0.19.2

### 修复

- **Deck 上百度扫码 TLS 证书失败**：诊断包确认 `SSLCertVerificationError: unable to get local issuer certificate`
  （SteamOS/Python 证书链问题）。v0.19.1 只给 `getqrcode` 加了 TLS/urllib 回退，本版补齐：
  - `fetch_qr_image()`：aiohttp 失败后用未校验 SSL 的 urllib 重试；
  - `poll_qr()`：先系统证书，失败后 `ssl=False` 重试；
  - `complete_login()`：同样两层 TLS 回退；
  - 全部失败时返回具体异常/HTTP 状态。
- 诊断包中版本仍为 0.18.0；更新到 0.19.2 后重新扫码即可。

### 变更

- 版本 0.19.1 → 0.19.2；测试仍 351。

## v0.19.1

### 修复

- **获取百度二维码失败**：`baidu_qr.request_qr()` 现在：
  - aiohttp 先使用系统证书；失败后重试跳过证书校验；
  - 仍失败则回退标准库 `urllib`（解决部分 Decky/SteamOS 环境 aiohttp TLS/CA 不可用）；
  - 错误消息带具体异常类型/HTTP 状态/响应片段，QAM 不再只显示笼统失败。
- 移除二维码前的 passport 首页预请求，避免多一次超时/风控；轮询与换 Cookie 仍按原流程。

### 变更

- 版本 0.19.0 → 0.19.1；测试仍 351。

## v0.19.0

### 新增

- **下载/安装目录支持 SD 卡选择**：
  - 新增 `storage_options.py`：解析 `/proc/mounts`，识别 `/run/media/*`（SteamOS SD）、`/media/*`、`/mnt/*`、`/storage/*`（DroidDeck）等可写挂载点，带剩余/总容量。
  - QAM 的「下载目录」「安装目录」下直接显示 SD 卡按钮：一键切到
    `<挂载点>/freedeckCY/downloads` / `<挂载点>/freedeckCY/installed`。
  - 没有检测到可写外置存储时显示提示；仍保留原来的目录选择器。
  - API：`GET /api/tianyi/storage/options`；main callable `get_tianyi_storage_options`。

### 变更

- 测试 349 → 351（SD/外置挂载识别、系统挂载过滤）。

## v0.18.0

### 新增

- **扫描已安装游戏**：网页库「已安装」页签新增「扫描已安装」按钮；后端扫描安装目录，
  按目录名匹配目录标题，把旧版本/手动安装、但状态库缺失的游戏补回已安装列表；
  能匹配 Steam 快捷方式时回填 AppID，支持启动/打开目录/卸载。
  - API：`POST /api/tianyi/installed/scan`
  - CLI/Decky callable：`scan_tianyi_installed_games`
  - 返回新增/跳过/未匹配数量，截断展示前 24 个，避免大目录卡 UI。

### 修复

- **百度扫码登录失败更可诊断**：二维码请求/轮询/换 Cookie 会保留 HTTP 状态与响应片段，
  QAM 失败状态直接显示具体错误；二维码会话增加 BAIDUID Cookie 并在轮询/换 Cookie 时复用，
  降低风控环境下的失败率。

### 变更

- 测试 348 → 349（扫描已安装回填）。

## v0.17.1

### 修复

- **Decky「从文件安装 ZIP」无反应**：Decky 对 `version=dev` 的本地 ZIP 会查找
  `顶层目录/plugin.json`（路径中恰好一个 `/`）；旧包把 `plugin.json` 放在 zip 根目录，
  Decky 静默 `return`，表现为点安装没反应。现在打包统一为：
  ```
  freedeckCY/
    main.py plugin.json package.json ...
  ```
  已用 ZipFile 校验 `freedeckCY/plugin.json` 命中 Decky 规则。
- 同步 `scripts/package.sh` 的结构校验（顶层只能有一个 `freedeckCY/`）与文档。

## v0.17.0

### 新增

- **百度网盘扫码登录（BDUSS/Cookie）**：
  - `passport.baidu.com` 二维码 + 长轮询 + `qrbdusslogin`，扫码确认后保存 `BDUSS/STOKEN/PTOKEN`，不依赖开放平台 App Key。
  - QAM「百度网盘（扫码登录）」：二维码直接显示、已扫码/已确认状态、取消/退出登录。
  - 百度链接优先走 Cookie 链路（`provider=baidu`）：`resolve_baidu_share` + `fetch_baidu_download_url`，aria2 带百度 Cookie/Referer/UA。
  - 没有 Cookie 时仍可回退到 OpenAPI（`provider=baidu_openapi`，需要 App Key）；OpenAPI 继续保留在设置里作为可选。
- 新增 HTTP API：`/api/tianyi/baidu/qr/{start,poll,cancel}`、`/api/tianyi/baidu/clear`。

### 变更

- `BaiduLoginState`（cookie/user_account/updated_at）持久化；面板增加 `baidu_login`。
- 测试 345 → 348（Cookie provider 计划/任务、扫码登录流程）。
- 实测 `getqrcode` 能返回二维码图片、`unicast` 未扫码时返回等待；扫码确认需要真机手机验证。

### 说明

- 二维码/轮询来自百度网页版接口，不是官方 OpenAPI；Cookie 失效需重新扫码。
- Cookie 仅存本地 state（0600），不写入日志/诊断。

## v0.16.0

### 新增

- **模拟器存档恢复**：
  - 同机恢复优先回到原路径；跨设备/路径不存在时回到平台默认存档根目录；只允许写入已知模拟器存档目录，防止恶意 manifest 写入 HOME 任意位置。
  - 覆盖已有文件前自动备份（`*.freedeckcy-bak-<时间戳>`），冲突需要确认。
  - 共享记忆卡逐个文件恢复，不再直接拒绝整个 `emulator_saves`。
- **共享存档按游戏拆分**：
  - PSP/PS3：读存档内 `PARAM.SFO` 的 `TITLE`，只把匹配当前游戏的 `SAVEDATA/<id>` / `savedata/<id>` 纳入该游戏。
  - 3DS：从 NCSD 头 `0x108` 读 Program ID，只匹配 `title/00040000/<titleid>` 目录。
  - PS1/PS2 单片记忆卡、Switch 存档目录暂无法按游戏拆分，仍按共享目录处理（恢复会整卡覆盖，需确认）。
- **PS1 多碟 `.m3u`**：
  - 安装目录内有多张 `.cue`/`.chd` 时自动生成 `freedeckcy-multidisc.m3u`（自然排序），DuckStation 直接启动合集。
  - 已有 `.m3u` 优先；单碟仍直接返回 `.cue`。

### 变更

- 测试 337 → 345。

## v0.15.0

### 新增

- **模拟器存档纳入云存档**：自动发现 GBA/PSP/NDS/PS1/FC/MD/3DS/PS2/PS3/Switch 的存档/记忆卡，随游戏退出自动上传；`source_strategy=emulator_saves`。
  - 单游戏存档（GBA/FC/MD/NDS）按 ROM 文件名匹配，避免把同目录其它游戏一起打包。
  - PSP/PS1/PS2/3DS/PS3/Switch 为共享记忆卡/标题目录，按路径签名去重，避免每个游戏重复上传。
  - 覆盖标准目录、portable 目录、Flatpak 数据目录（mGBA/PPSSPP/DuckStation/PCSX2/Azahar）。
  - QAM 新增「包含模拟器存档」开关（默认开）；关闭后只上传 PC/Proton 存档。

### 变更

- 测试 330 → 337（新增模拟器存档发现与开关用例）。

### 说明

- 目前只做**上传**；云端模拟器存档的恢复路径映射尚未做（PC 存档恢复不变）。

## v0.14.1

### 修复

- **3DS（Azahar）在 SteamOS 3.9.5 无法启动**：
  - SteamOS 上优先使用官方 **Flatpak（Flathub `org.azahar_emu.Azahar`）**，首次安装时自动 `flatpak remote-add` + `flatpak install`；Flatpak 自带运行时，避开官方 AppImage 在 Steam Deck 上的 glibc/AppImage 兼容问题。
  - 非 SteamOS / 无 Flatpak 环境回退官方 AppImage；`FREEDECKCY_AZAHAR_BIN` 优先于 Flatpak。
  - 3DS 启动脚本强制 `QT_QPA_PLATFORM=xcb`、`SDL_VIDEODRIVER=x11`，规避 Game Mode/Wayland 崩溃。
  - 3DS system files 增加 Flatpak 数据目录：`~/.var/app/org.azahar_emu.Azahar/data/{azahar,azahar-emu}/sysdata`。
  - 已安装的 3DS 游戏在插件启动后自动修复启动脚本（AppImage → Flatpak），无需重装游戏。
- 测试 326 → 330。

## v0.14.0

### 新增

- **百度网盘（官方 OpenAPI）**：
  - 移植 v0.6 的 `baidu_client.py` / `baidu_openapi_client.py`，安装计划与下载任务支持 `baidu_openapi` 来源。
  - QAM「设置 → 百度网盘（官方 OpenAPI）」：填写 App Key/Secret Key、获取授权链接、粘贴授权码、清除授权；token 过期自动 refresh。
  - 安装时自动解析公开分享、转存到 `/FreedeckTmp`、获取 dlink，aria2 使用 `Referer: https://pan.baidu.com/disk/home` + `UA: pan.baidu.com` 下载；安装完成后清理转存文件。
  - 支持 `FREEDECKCY_BAIDU_OPENAPI_APP_KEY` / `SECRET_KEY` / `REFRESH_TOKEN` 环境变量。
- **仓库提交/目录支持百度链接**：`submissions` 接受 `pan.baidu.com` / `yun.baidu.com`，合并时 `server=b`；目录校验与加载同时支持天翼/百度。
- 新增 HTTP API：`/api/tianyi/baidu/openapi/{app,authorize-url,exchange,clear}`。

### 变更

- 任务记录新增 `provider` / `share_url` / `share_ctx`；重新获取直链按来源分支。
- 测试 314 → 326（新增百度来源识别、token 刷新、安装计划、任务头、授权码交换、百度提交等用例）。

### 说明

- 只接官方 OpenAPI，不实现 BDUSS/Cookie 网页抓取或 CDP；用户需自行在百度网盘开放平台创建应用并授权。

## v0.13.0

### 新增

- **仓库游戏提交**（对应原版资源池投稿字段）：
  - GitHub Issue 表单 `.github/ISSUE_TEMPLATE/submit-game.yml`：名称/英文名/平台/分享链接/提取码/分享用户版本/可执行文件名/网盘路径。
  - PR 流程 `submissions/*.json`（schema + 示例），支持批量提交。
  - `scripts/validate_submissions.py`：平台、分享链接、`openpath`、重复 shareCode 校验；已接入 CI。
  - `scripts/merge_submissions.py`：dry-run / `--apply` 合并进目录 CSV，自动分配 `game_id`，已合并文件移到 `submissions/merged/`。
  - 网页库工具栏新增「提交游戏」按钮，直接打开 GitHub Issue 表单。
- 新文档 `submissions/README.md`，字段表、规则、维护者命令。

### 变更

- 测试 308 → 314。

## v0.12.0

### 新增

- **模拟器 BIOS/固件部署（参考 v0.6 / NewFreedeck）**：`bios/<platform>/` 里可以直接放原始文件或 zip/7z/rar 压缩包，安装时用 7zz 解压并部署到模拟器实际读取的位置。
  - PS1/PS2：BIOS 复制到 portable 目录 + DuckStation/PCSX2 用户目录；自动写/修复 `portable.txt`、`settings.ini`、`PCSX2.ini` 的 BIOS 搜索路径。
  - NDS：`bios7.bin`/`bios9.bin`/`firmware.bin`/DSi 固件复制到 melonDS 目录。
  - Switch：`prod.keys`/`title.keys` 复制到 Eden keys；固件压缩包解压出 `.nca` 后部署到 `nand/system/Contents/registered`。
  - PS3：检测到 `PS3UPDAT.PUP` 且 `dev_flash` 为空时，自动执行 `rpcs3 --installfw`。
  - 3DS：system files 复制到 Azahar/Citra 的 sysdata 目录。
- **Portable 配置**：mGBA（`portable.ini` + `qt.ini` 全屏）、PPSSPP（`portable.txt` + `ppsspp.ini` 全屏）、DuckStation/PCSX2（BIOS 搜索目录/全屏）。
- 安装消息会列出 BIOS/固件部署结果与缺失提示。

### 变更

- 服务层安装流程改为统一调用 `emulator_setup.setup_emulator()`；旧 `prepare_bios()` 保留兼容。
- 测试 302 → 308。

## v0.11.0

### 新增

- **补齐模拟器平台**：
  - 3DS：Azahar（官方 AppImage，**仅 x86_64**；需要 system files）
  - PS2：PCSX2 2.8.2（**仅 x86_64**；需要 PS2 BIOS，安装时复制到 PCSX2 bios 目录）
  - PS3：RPCS3（**仅 x86_64**；需要 PS3 固件）
  - Switch：Eden 0.2.1（**x86_64 + aarch64**；需要 prod.keys 与固件）
- **架构能力矩阵**：x86_64 显示全部 10 个平台；aarch64 只显示有官方 arm64 包的平台（GBA/PSP/NDS/PS1/FC/MD/Switch），3DS/PS2/PS3 自动隐藏（目录条目与平台筛选条都不显示）。
- 模拟器 setup 提示：BIOS（PS1/PS2）、固件/keys/system files（PS3/Switch/3DS）会在安装弹窗和安装消息里提示；不阻断安装。
- 新环境变量：`FREEDECKCY_AZAHAR_BIN`、`FREEDECKCY_PCSX2_BIN`、`FREEDECKCY_RPCS3_BIN`、`FREEDECKCY_EDEN_BIN`。

### 变更

- 目录列表支持平台白名单：按当前架构过滤条目、平台/分类计数。
- 测试 295 → 302。

## v0.10.0

### 变更

- **模拟器全部改为在线下载**：移除内置 mGBA AppImage、`make emulator-runtime` 与 `defaults/runtime/mgba/` 的打包集成；GBA/PSP/NDS/PS1/FC/MD 六个平台都在首次安装时从官方 release 下载，缓存到 `~/.local/share/freedeckCY/emulators/<platform>/<arch>/`。
- 插件包不再包含任何模拟器二进制，体积由约 68MB 降到约 45MB；模拟器下载一次后离线可用。
- `emulator_status` 不再返回 `source=bundled`；无本地版本时显示 `source=download`。
- 保留 `FREEDECKCY_*_BIN` 覆盖与手动预置缓存（离线环境可自行放入对应目录）。

## v0.9.0

### 新增

- **PS1（DuckStation）**：官方 AppImage（x86_64 / arm64），支持 `.cue/.m3u/.chd/.iso/.pbp/.bin`；启动 `-batch -fullscreen`。
  - **BIOS**：把 `scph*.bin` 放到 `~/.local/share/freedeckCY/bios/ps1/`，安装时自动复制到 DuckStation 的 bios 目录；缺 BIOS 时安装消息/库页弹窗会提示。
- **FC（Mesen2）**：支持 `.nes/.fds/.unf/.unif`，官方 Linux x64/arm64 zip，启动 `/fullscreen`。
- **MD（Mesen2）**：支持 `.md/.gen/.smd/.bin/.32x`，与 FC 共用同一份 Mesen2 缓存。
- 模拟器支持范围扩展到 PC + GBA/PSP/NDS/PS1/FC/MD；PS2/PS3/3DS/Switch 因仅 x86 或依赖 BIOS/固件暂未接入。

### 变更

- 新环境变量：`FREEDECKCY_DUCKSTATION_BIN`、`FREEDECKCY_MESEN_BIN`。
- 模拟器状态新增 `bios_required` / `bios_present` / `bios_dir`；库页弹窗显示 BIOS 提示。
- 测试 289 → 295。

## v0.8.0

### 新增

- **Ludusavi 存档清单**：内置 53,549 款 PC 游戏的存档路径（MIT，`defaults/ludusavi/`），按标题/Steam ID 匹配，解析 `<base>` / `<winAppData>` / `<winLocalAppData>` / `<winDocuments>` 等占位符到 Proton 前缀，与原有目录扫描合并。
- **gamewatch 自动同步**：后台每 8 秒扫描 `/proc/*/cmdline`（无 `/proc` 时回退 `pgrep -f`），游戏退出后**只上传该游戏**的存档；`cloud_save_auto_upload` 默认开启，QAM「云存档上传」里可关闭。
- **存档指纹去重**：按文件相对路径/大小/mtime 计算指纹并持久化；未变化的游戏自动跳过，避免每次退出都产生新版本。
- `make ludusavi-manifest`：从上游 YAML 重新生成清单（PyYAML 仅构建时需要）；`FREEDECKCY_LUDUSAVI_MANIFEST` 可覆盖路径。

### 变更

- 云存档上传任务支持 `game_ids` 过滤（手动上传仍处理全部）。
- 测试 280 → 289。

## v0.7.0

### 新增

- **通用模拟器注册表**：`py_modules/emulator_manager.py` 改为按平台描述（官方资产、启动参数、ROM 扩展名、环境变量），后续平台只需加一条配置。
- **PSP（PPSSPP）**：支持 `.iso/.cso/.pbp/.elf`；首次安装按需下载官方 AppImage（x86_64 / aarch64，约 46–48MB），启动加 `--fullscreen`。
- **NDS（melonDS）**：支持 `.nds/.dsi/.srl`；首次安装按需下载官方 AppImage zip（x86_64 / aarch64，约 32MB），自动解包。
- 已安装的模拟器缓存到 `~/.local/share/freedeckCY/emulators/<platform>/<arch>/`；`FREEDECKCY_PPSSPP_BIN` / `FREEDECKCY_MELONDS_BIN` 可覆盖。
- 诊断包 `emulators` 改为输出所有已接入平台的状态（本地/需下载/不可用）。

### 变更

- 库页允许安装 GBA / PSP / NDS；弹窗显示对应模拟器名称。
- 安装计划不再要求模拟器已存在：可下载的平台会标记 `source=download`，安装完成时再拉取；失败会写入安装消息。
- 测试 271 → 280。

## v0.6.2

### 新增

- **远程 JSON 目录**：`FREEDECKCY_CATALOG_JSON` 现在支持 `https://` URL（例如 `raw.githubusercontent.com/.../catalog-json/all.json`），下载后缓存到 `~/.local/share/freedeckCY/catalog-remote-cache.json`，6 小时内直接读缓存；网络失败时用旧缓存，缓存也没有则回退 CSV。
- 目录来源 `source` 新增 `json-url` / `json-url-cache`，诊断包可见。

### 变更

- 远程目录下载上限 64MB、超时 10s；实测 7084 条 4.9MB。
- 测试 271 → 275。

## v0.6.1

### 新增

- **运行时 JSON 目录**：新增 `FREEDECKCY_CATALOG_JSON` 环境变量，可直接加载 NewFreedeck 兼容 JSON（如 `catalog-json/all.json`）；支持 `variants` 去重、保留 `openpath`，文件缺失/为空时自动回退 CSV。
- 仓库内提交 `catalog-json/` 快照（`all.json` / 平台 / 精选 / `manifest.json` / schema / `emu.example.json`），clone 后可直接读取或自托管；新增一致性测试。
- 新增 `scripts/export_remote_catalog.py` + `make catalog-json`，以及 [docs/UPSTREAM_SERVER.md](docs/UPSTREAM_SERVER.md)（`panyiwei.xyz` 依赖逆向与替代方案）。

### 变更

- 诊断包 `catalog` 字段新增 `source` / `json_path`。
- 测试 260 → 271。

## v0.6.0

### 新增

- **GBA 模拟器闭环（x86_64 + ARM64）**：GBA 资源从“只可浏览”变为可安装、可启动。
  - 内置 mGBA 0.10.5 官方 AppImage（x64 / arm64，各约 24MB）；首次使用 `--appimage-extract` 解包到用户目录，不依赖 FUSE（DroidDeck/proot 可用）。
  - 天翼分享分页查找目标 ROM（一个分享含数百个 ROM），按目录 `openpath` 精确选择文件。
  - 安装完成自动生成 `<install_dir>/launch-freedeckcy.sh`，写入 Steam 快捷方式；**不写 Proton 映射**（原生 Linux）。
  - 已安装记录新增 `platform` / `emulator` / `rom_path` / `launcher_path`，列表与诊断可见。
- `make emulator-runtime`（`scripts/fetch_emulator.sh`）：按架构下载 mGBA AppImage，打包时自动带上对应架构。
- 库页允许 GBA 安装，弹窗显示“模拟器：mGBA”。

### 变更

- 非 PC 平台：GBA 放行，其余平台仍拒绝并提示“暂未接入模拟器”。
- `resolve_share()` 新增 `target_name` / `max_pages` 参数，支持分页定位文件。
- 打包按架构裁剪 `defaults/runtime/mgba/`，并检查 `mGBA.AppImage` 是否存在。
- 测试 251 → 260。

## v0.5.0

### 新增

- **目录浏览**：库页打开即浏览全部 7084 条资源（不再必须先搜索），支持平台/分类筛选、分页（L1/R1、PageUp/PageDown 或按钮）与排序（默认/名称/大小）。
- **已安装页签**：库页可切换「游戏库 / 已安装」；已安装卡片支持启动（`steam://rungameid/<appid>`）、打开目录、卸载；手柄 A 启动、Y 打开目录、Delete 卸载、X 切换页签。
- **诊断导出**：`GET /api/tianyi/diagnostics/export` 生成 zip（diagnostics.json + 日志末尾 300 行 + README），cookie/token 与 HOME 路径自动脱敏；库页「导出诊断」一键下载。
- **更新检查**：`GET /api/tianyi/update-check` 对比 GitHub 最新 Release（1 小时缓存），库页「检查更新」提示并可打开 Release 页。

### 变更

- `GET /api/tianyi/catalog` 新增 `sort` 参数（`title` / `size_desc` / `size_asc` / `platform`）。
- 新增接口：`GET /api/tianyi/installed`、`POST /api/tianyi/installed/launch|open-folder|uninstall`、`GET /api/tianyi/diagnostics[/export]`、`GET /api/tianyi/update-check`。
- 修复库页卡片焦点环在平台/分类筛选条存在时偏移的问题。
- 测试 242 → 251。

## v0.4.0

### 新增

- **DroidDeck 适配（Android/ARM64）**：新增 `make package-droiddeck` 产出 `-arm64` 插件包；运行时按 `platform.machine()` 选择 `aarch64` 版 aria2c / 7zz / node。
- **Proton 工具自动判断**：检测到 DroidDeck 时自动改用 `droiddeck-proton-arm64`（若 `config.vdf` 出现 11 版则用 `droiddeck-proton-11-arm64`）；新增设置项 `proton_tool`（`auto` / `none` / 指定工具名）与环境变量 `FREEDECKCY_PROTON_TOOL`。
- **双 Steam 客户端处理**：DroidDeck 的 x64 Steam 客户端有独立 HOME（`~/.droiddeck-x64/.local/share/Steam`）；若其正在运行（`steam.pid`）则优先写入该客户端。
- 新增 [docs/DROIDDECK.md](docs/DROIDDECK.md)：安装、构建、路径、Proton、排障与已知限制。

### 变更

- 打包脚本支持 `PACKAGE_ARCH=x86_64|aarch64|all`，单架构打包会裁剪其它架构运行时。
- `GET /api/tianyi/settings` 返回 `proton_tool_resolved` 与 `droiddeck_detected`。
- 测试 233 → 242（新增 DroidDeck 检测、ARM 工具选择、双客户端路径、设置往返等用例）。

## v0.3.1

### 新增

- **目录数据体检**：`scripts/validate_catalog.py` + `make validate-catalog`，检查重复 game_id / 非法链接 / 空标题 / 分类混入平台名 / 封面覆盖率；CI 增加 strict 校验步骤。
- **分类清洗**：`scripts/normalize_catalog_categories.py` + `make normalize-catalog`，剔除分类里的平台名（GBA、Switch 等）、统一分隔符与去重；模拟器行清洗后为空时补“模拟器”。

### 变更

- 目录数据已清洗：606 行 categories 变更，分类里不再出现平台名（`GBA` 553 条、`Switch` 42 条已并入“模拟器”分类）。
- 测试 231 → 233（新增分类清洗与数据洁净度用例）。

## v0.3.0

### 新增

- **内置目录扩充到 v0.6 全量数据**：`defaults/tianyi_catalog/freedeckcy_catalog.csv`，7084 条有效资源、11 个平台（PC 2540 / FC 1475 / NDS 722 / PSP 575 / GBA 553 / 3DS 305 / PS2 250 / PS1 194 / PS3 194 / MD 191 / Switch 85），并随包附带 3470 行封面索引。
- **平台筛选**：库页新增平台筛选条（全部平台 / PC / FC / NDS …），与分类筛选条并存；手柄焦点序列更新为 搜索框 → 搜索按钮 → 平台条 → 分类条 → 卡片。
- **网页版分享链接**：支持 `https://cloud.189.cn/web/share?code=…`（FC/GBA/MD 等模拟器资源使用该形式）。
- **封面覆盖**：合并后的目录有 6823 条自带封面，店铺页不再依赖实时搜索。

### 变更

- 目录文件切换为 `freedeckcy_catalog.csv`（旧 `gamebox_all_links_*.csv` 保留为回退）。
- 非 PC 平台资源当前**只可浏览、不可安装**：库页点击会提示“未集成模拟器”，后端安装计划也会拒绝，避免误下整包。
- 测试 227 → 231。

## v0.2.0

### 新增

- **目录平台化**：目录条目新增 `platform` / `cover_url` / `cover_portrait_url` / `steam_appid` 字段，缺失平台默认 `pc`；搜索接口支持 `platform` 与 `category` 筛选，返回平台与分类计数。
- **封面索引**：支持可选的 `defaults/tianyi_catalog/cover_index.csv`（按 `game_id`、标题匹配），命中后直接用本地封面，不再请求 Steam 商店；有 `steam_appid` 时可直接合成 Steam CDN 封面。
- **封面磁盘缓存**：运行时解析到的封面写入 `~/.local/share/freedeckCY/tianyi/cover_cache.json`（0600、TTL 7 天），重启插件后仍生效。
- **库页分类筛选**：搜索结果上方新增分类筛选条（全部 / 动作冒险 / 角色扮演 …），支持手柄方向键在筛选条与卡片间导航；卡片显示平台标签。

### 变更

- 目录接口 `/api/tianyi/catalog` 新增 `platform`、`category` 参数，响应新增 `platforms`、`categories` 字段。
- 修正目录环境变量名为 `FREEDECKCY_GAME_CATALOG_CSV`（兼容旧名）。
- 测试 220 → 227。

## v0.1.1

### 新增

- **卸载回收 Proton 前缀**：卸载时可选择同时删除 `steamapps/compatdata/<appid>`；确认框会先显示安装目录与 Proton 前缀各自占用，默认只删游戏文件。跨 Steam 库定位，路径结构校验后才删除。
- **解压前 `7z t` 校验**：解压前先测试归档完整性；校验失败会隔离坏文件并用原直链自动重新下载一次，重下完成后自动继续安装。7z 不可用时自动跳过校验，不影响安装。
- **失败任务重试**：QAM 任务行新增「重试」按钮。文件已完整时直接重新安装；不完整则重新获取直链续传。
- **`make doctor` 环境诊断**：一条命令输出系统/架构、Python 版本、运行时二进制、Steam 根与库、state.json、日志最近错误、端口与 `/_healthz`、天翼云盘连通性，只读。

### 变更

- 版本号 0.1.0 → 0.1.1。
- 测试从 215 增加到 220（新增卸载清理、7z 校验失败自愈、任务重试等用例）。

## v0.1.0

首个独立版本：

- 从上游 Freedeck 早期版本 fork，更名 FreedeckCY，状态目录 `~/.local/share/freedeckCY`、日志 `/tmp/freedeckcy.log`、Launch token `freedeckcy:tianyi:`。
- 继承并整合三轮工程补全：运行时获取与打包、P0 缺陷修复、分卷分组安装、aria2 运行时复用与直链原地换链、Steam 多库/SD 卡/Flatpak、Steam 配置写前备份与 `DevkitGameID` 去重。
- 215 个 pytest 用例；GitHub Actions（pytest + pnpm build）。
