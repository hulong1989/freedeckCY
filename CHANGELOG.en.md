## v0.58.39

**FreedeckCY fixes Baidu “HTTP405 rate limited” after a successful login: it was a header-triggered WAF block, not rate limiting.**

- **Measured root cause**: from the same egress IP, `pan.baidu.com/rest/2.0/xpan/nas?method=uinfo` with only `User-Agent + Cookie` (optionally `Accept`/`X-Requested-With`) returns HTTP 400 JSON (reaches business logic); adding **`Referer`, `Origin` or `Accept-Language`** returns 405 HTML, and for ~30–60s all following pan requests from that IP also get 405 (minimal request works again after cooldown). 0.58.38's `check_baidu_web_health` and download/share/list pan requests still sent those headers, so a successful login was reported as “rate limited”.
- **Fix**: added a pan header denylist + `_pan_min_headers()` in `baidu_client`; all pan/business requests (health, verify, share verify/list, resolve, transfer, filemetas, dlink, delete, home) now use minimal safe headers (UA + Cookie + required Content-Type/Accept) and **drop Referer / Origin / Accept-Language**; urllib fallbacks filter them too. `baidu_qr` `_pan_api_headers`/`_auth_hop_headers`/`_pan_home_headers` cleaned; **passport QR getqrcode/poll/qrbdusslogin headers unchanged** (scan-confirm fix not regressed). 405 cooldown kept as fallback.
- **Deck evidence**: on 0.58.38 Baidu is logged in (account 同福山庄; 10 cookies incl. BDUSS/STOKEN/PTOKEN), yet health was 405; minimal-header fake-cookie test returns HTTP 400 errno=-6 (normal business), not 405. After updating, reload the plugin to clear the module-level 90s cooldown.
- **Tests**: full **5208 passed / 4 skipped**; new header assertions for health/share/verify/transfer/filemetas/dlink/delete and unchanged passport QR headers. Windows 0.12.44 synced (helper rebuild).
## v0.58.38

**FreedeckCY fixes Baidu scan getting stuck on “scanned, confirm on phone” and then expiring (seen on 0.58.37).**

- **Root cause**: Baidu's confirmation ticket `v` is valid for roughly 2 seconds, while after scanning the frontend polled only every **5 seconds** (and reset to 5s on scanned), often missing it. The parser also treated `status=1` as scanned and dropped `v` even when present. Poll response cookies were not carried into the ticket exchange, getqrcode/poll used the passport Referer (current netdisk flow references use `https://pan.baidu.com/`), and long-poll timeout was only 8s.
- **Fix**: after scanned, poll every **500ms** (waiting 1000ms) with an in-flight seq guard; any non-empty `v` becomes confirmed (including `status=1+v`); poll Set-Cookie is written to the shared cookie dict for `complete_login`; getqrcode/poll/qrbdusslogin use `Referer: https://pan.baidu.com/`; backend long-poll 8s→20s. `status=1` without v stays scanned; `status=2` stays expired.
- **Windows 0.12.43**: helper `_baidu_poll_timeout` default 20s; `status=1+v` is confirmed by latest baidu_qr; the same cookies dict updated during poll reaches complete_login; no 5s wait after scanned; no UI change.
- **Tests**: full **5205 passed / 4 skipped**; UI harness QR 243 / Baidu 321; new poll→confirm timing, status=1+v, shared-cookie, Referer, 20s timeout, 500ms polling/no concurrent queue tests.
## v0.58.37

**FreedeckCY fixes Quark/Xunlei QR generation failing when the trimmed SteamOS Python lacks `xml.etree`.**

- **Root cause**: SVG QR generation imports `qrcode.image.svg` → `xml.etree.ElementTree`. The trimmed SteamOS/Decky Python has no `xml.etree`, so 0.58.35 failed at Quark start with `ModuleNotFoundError: No module named 'xml.etree'` (user saw “failed to get Quark QR: QR component unavailable”); same for Xunlei. 0.58.36 added a PNG fallback but still tried SVG first and could surface the old error.
- **Fix**: `_build_qr_images` is now **PNG-first** (pure qrcode matrix + zlib/struct; no xml.etree / Pillow / lxml). SVG is only an optional extra field; failures are silently ignored. A successful PNG never fails or warns because SVG/XML is missing. Quark/Xunlei QR always return PNG `qr_data_url`; QAM prefers PNG.
- **Windows 0.12.42 sync**: helper no longer imports `qrcode.image.svg` at module import (lazy only when generating SVG); Quark/Xunlei `qr_ready` builds PNG first and no longer fails if SVG fails; `image_base64` remains preferred.
- **Tests**: new regression “missing xml.etree still returns PNG from `_build_qr_images`”; full pytest 5199 passed / 4 skipped; helper 51; Node 119.
- **Tip**: after updating the plugin, restart Steam/Decky or reload the plugin so the old backend process exits; if the old “QR component unavailable” error remains, the 0.58.35 backend is still running.
## v0.58.36

**FreedeckCY fixes the regressions seen after 0.58.35: Baidu/Quark still failing after scan confirmation, Baidu HTTP405 rate limiting, and wrong QR content on Windows Baidu.**

- **Baidu HTTP405 root cause**: after scan confirmation `complete_login` ran a uinfo→gettemplatevariable→list verification, then the success callback ran an automatic health check — several rapid calls to `pan.baidu.com` triggered WAF rate limiting (all pan paths returned 405), making a fresh login fail and its credentials get discarded. Now: **BDUSS + drive STOKEN are saved as success immediately**; blocking verification is off by default; a `stokenList` `netdisk#` token is used directly and skips the auth hop; only missing BDUSS/STOKEN fails. 405 sets a **90s cooldown**; during cooldown health/verify return `stage:"unavailable", transient:true` (“Baidu API temporarily rate-limited (HTTP405), login retained; retry later”); `check_baidu_web_health` defaults to one uinfo request to avoid triggering limits again.
- **Baidu local QR fallback**: `request_qr()` returns the real `qr_content` (`wappass.baidu.com/wp/?qrlogin&t=…&sign=…&cmd=login&lp=pc&adapter=3&tpl=netdisk…`); if `fetch_qr_image` fails/returns HTML, a pure-Python PNG is built locally with the vendored qrcode matrix (`qr_data_url`). Never encode the image URL as QR content.
- **Credential strictness**: Baidu default path no longer saves passport `pp#` STOKEN (only `netdisk#` or pan STOKEN from the auth hop; when auth hop is 405/cooldown no bad value is saved); Quark `account/info` must be non-empty JSON with explicit success (empty body/HTML/missing success fail); Xunlei non-transient refresh failure becomes `login_invalid` asking to rescan.
- **Quark**: `_verify_quark_capability` (/config→/file/sort) is no longer a blocking step (only env-gated diagnostics); success requires account/info OK + login_method + drive-pc flush + non-empty `__puus`; missing `__puus` retries flush once; 18s budget. Health 405/5xx/429/HTML/network → `unavailable`, login retained, 30s cooldown; 401/403 remain login-invalid.
- **Xunlei**: health 405/5xx/429/HTML → `unavailable` + cooldown; refresh transient error with an invalid old token → `unavailable` instead of false `login_invalid`.
- **PNG QR fallback**: Quark/Xunlei snapshots now include `qr_data_url` (pure-Python PNG) alongside `qr_svg`; QAM prefers PNG (some environments may not show SVG data URIs); Baidu accepts qr_data_url (including local fallback) and qr_svg fallback.
- **UI**: removed automatic health checks after Baidu/Quark/Xunlei QR success (manual “check login” only); `unavailable`/405/rate-limit shows amber “login retained; API temporarily limited, retry later” instead of a red failure; logged-in state/account preserved. Tianyi read-only auto health kept.
- **Windows 0.12.41**: fixed Baidu helper encoding `imgurl` as QR content (now real `qr_content`/PNG; Electron prefers imageBase64); Quark helper non-blocking + flush retry + PNG; synced quark_client 405 cooldown/unavailable.
- **Tests**: full **5198 passed / 4 skipped**; UI harness QR 243 / Baidu 304 / bridge 50; Windows Node 13 suites 119 tests, helper 51 tests. Real-phone scan/download still unverified; if Baidu still returns 405, wait a few minutes for the WAF cooldown.
## v0.58.35

**FreedeckCY Tianyi / Baidu / Quark / Xunlei login overhaul; Tianyi QR is now native in QAM.**

- **Tianyi (root cause: legacy appId)**: the old `loginUrl.action?pageId=1` landed on legacy `appId=cloud`, so QR sessions never matched the current official PC client. Now: `unifyLoginForPC.action` → official **appId 9317140619 / 7.2.4.0**, `clientType=10020` (login entry) / `1` (QR poll), `cb_SaveName=3`, `isOauth2=false`, `state=""`, `paramId`, `REQID/lt/Referer` and a persisted **`user-finger`**; QR content is `getUUID.uuid` (full `qrClinentLogin` URL, image decoded and matched); one stateful CookieJar throughout.
- **Tianyi exchange**: on status 0 → `getSessionForPC.action` (with appId + TELEPC/7.2.4.0/web_cloud.189.cn, retry without appId per OpenList) → `ssoLogin.action` (no-follow 302, read `COOKIE_LOGIN_USER`) → `getUserBriefInfo` + portal fallback validation, only then persist; no false success without a usable cookie. `get_user_account/check_login_state` distinguish explicit invalid vs transient (portal timeout/5xx retains local login); finalize 20s / start 30s budgets; verify retry on transient.
- **Baidu**: `stokenList` parsing (`netdisk#` drive STOKEN preferred over `pp#` passport); `complete_login` validates candidates (uinfo + gettemplatevariable + bdstoken list advisory) and only saves a verified cookie; `gid`/`callback`/`logPage` on QR; polling tolerates 4xx/5xx/HTML/timeouts/unknown errno for 4 attempts then fails; errno 50000 risk-control fails fast; WAF HTML rejected for QR image; health classifies risk/restricted/login_invalid/stoken_invalid.
- **Quark**: `_http_json_once` merges Set-Cookie from 302 history (`__puus` rotation no longer lost); 7-step ticket exchange + drive-pc `/config`→`/file/sort` capability fallback; empty `__puus` rejected; 5xx/408/429/timeouts/200-non-JSON stay waiting (5-attempt cap).
- **Xunlei**: **retains the real-scan-verified old `XW5SkOhLDjnOZP7J` + v3 `qrlogin?redirect_uri=` wrapper** (the new NAS client's bare verification URL was verified 404 and is not the main path; constants kept only); accepts `verification_url_qrcode` first; refresh 5xx/429/network are transient, not login invalid; QR success clears stale cookie; polling transient 5-attempt cap.
- **Login UI**: **Tianyi account section now uses native QAM QrLoginPanel** (new RPCs `start_tianyi_qr_login/poll_tianyi_qr_login/stop_tianyi_qr_login/get_tianyi_qr_login_image/check_tianyi_login_health`; stage mapping running→waiting, await_confirm→scanned; base64 image independent of local port; bridge kept as fallback; main panel login also native QR). Baidu/Quark/Xunlei auto health-check after QR success; generation/epoch guards prevent logout/rescan races; QrLoginPanel cancels active sessions on unmount; expiry/retry/image-failure/cancel harness coverage. 15+ new i18n entries.
- **Tests**: full **5126 passed / 4 skipped**; UI harness QR **231 checks** / Baidu **202** / bridge 50; `tsc --noEmit` 0; ruff pass. New `test_tianyi_qr_login_new_appid.py` (17), `test_tianyi_qr_login_rpc.py`, etc.
- **Unverified**: real phone scan success (no account/phone; based on latest open-source real-scan implementations + live probes), Steam Deck hardware (offline), Windows real hardware; Tianyi getSessionForPC/ssoLogin 302 remains the highest-risk success path.
## v0.58.34

**FreedeckCY library auto-shuffle: no need to press "Shuffle" — the Discover view rotates every 15 seconds while you stay on it.**

- The default Discover view now auto-rotates: every 15 seconds a new seed replaces the hero, category shelves, recently-updated shelf and the current game list; the manual "Shuffle" button is removed (clicking the active Discover sort chip still reshuffles immediately).
- Auto-rotation pauses to avoid interrupting: while loading, when search/filters are open, in batch mode, during install/health checks, while a game detail modal is open, after loading page 2+, while scrolled down (scrollTop > 96), and while the page is hidden. It resumes at the top / after closing the detail modal.
- A "Auto-shuffle every 15s" hint is shown when auto-rotation is active; opening the library, refreshing the catalog and clearing filters still roll a seed immediately; load-more stays duplicate-free per seed.
- Added `LIBRARY_DISCOVER_AUTO_ROTATE_MS = 15000`, `libraryDetailOpenRef` detail pause, and timer cleanup.
- Tests: `test_ui_auto_rotates_discover_on_timer_without_manual_button` etc.; full **4999 passed / 4 skipped** (node on PATH); `tsc --noEmit` 0.

## v0.58.33

**FreedeckCY Library "Discover" shuffle: each open / shuffle shows different games instead of always the first 30 in catalog order.**

- Default sort is now **Discover** (`sort=discover`): each open generates a random seed; `GameCatalog.list` orders by stable `blake2b(seed:game_id)`; "Load more" with the same seed is duplicate-free and complete, a new seed shuffles again; explicit default/name/size sorts stay deterministic.
- Added a **Shuffle** button in the search row (shown in Discover mode); top "Refresh" and "Clear filters" also roll a new seed; closing and reopening the library reshuffles; the hero eyebrow reads "Featured · Random Picks" in Discover mode.
- **Recently-updated shelf rotates too**: `get_tianyi_catalog_update(max_items=50)` fetches up to 50 recent additions and the shelf shows 12 selected by the same seed (unchanged when there are ≤12).
- Discover is not counted as "filtered", so the default view still shows the hero, recently-updated shelf and category shelves; hero/category shelves now vary with the shuffled first page.
- Backend: `GameCatalog.list(seed=...)`, `catalog_flow.list_catalog(seed=...)`, RPC/HTTP `seed` passthrough; a missing seed is generated and returned in the response for cursor continuation.
- Tests: new `tests/test_library_discover.py` (8) + service-level seed passthrough in `test_library_prefs.py` (1); full **4998 passed / 4 skipped**; `tsc --noEmit` 0.

## v0.58.32

**FreedeckCY cloud-drive QR login + download end-to-end fixes** (Tianyi / Baidu / Quark / Xunlei; paired with the rebuilt Windows 0.12.38 cloud helper).

- **Quark QR login no longer reports false success**: the ticket exchange now runs `account/info → user_login_method_info → drive-pc auth/pc/flush → config`, merges cookies across all quark.cn domains and requires `__puus`; an invalid ticket's HTTP 200 + `success:false` + ctoken is no longer saved as success. `50004003` stays "scanned, waiting for confirm" and keeps polling; transient network/5xx poll failures keep the QR alive.
- **Quark downloads**: share resolution recursively expands folders in BFS (keeps folder + all descendant leaves with `path`/`folder_path`/`depth`; `902a4e4d4e2d` now expands Sakura Wars / 10 parts, `0abcf79ad933` → Dinghai / 3 files); switched to the official PC client UA (large-file 23018); drive-pc save host first; rotated cookies (`__puus` etc.) are written back to the store after resolve/direct-link/retry, and retries use the newest cookie for headers.
- **Xunlei**: refresh_token support (`refresh_xunlei_access_token`, rotated refresh/expires_at; one automatic refresh on expiry/401); post-login transfer download link (same-owner direct / other-owner share/restore→tasks→files?usage=CONSUME, rename-retry when an archive has no link); resolve records sharer_id/ancestor_ids; QR slow_down backs off 5s and stores expires_at; health check refreshes before probing.
- **Baidu QR parsing P0**: the live `qrbdusslogin` response has a single-quoted-key `data` object (not strict JSON), so the old parser failed and lost the real error message. Added a no-eval JS-literal converter that parses `session`/`user` and error prompts. `complete_login` now separates pan-domain cookies, performs the passport auth hop to obtain pan STOKEN, takes the new BAIDUID from the login response, and actually passes QR cookies in the urllib fallback; the first poll no longer wipes `qr_data_url` (QR image used to disappear after 5s).
- **Baidu downloads**: bdstoken page fallback changed to `/disk/main`→`/disk/home` (old `/disk/home` 302→405); transfer/filemetas auth-expiry and security-verification errors are actionable; retries pass `file_name` and old tasks fall back to persisted `baidu_transfer_path`; BDUSS check is unified to cookie names starting with `BDUSS` (`BDUSS_BFESS` valid, `XBDUSS` not).
- **Tianyi folder shares (all 194 PS3 entries etc.)**: `_parse_files` now also reads `fileListAO.folderList`, keeps folder entries and BFS-expands leaves (`name` basename, `path` relative, `folder_path`; root/sub directories paginate 60/page; target folder expands only that subtree, target leaf stops early). PS3 `openpath=CH097` now returns 186 entries (180 folders + 6 parts); a 722-file share without target no longer stops at 60. The pure-Python fallback uses `rootFileId` for folder roots (old shareId → 400 FileNotFound) and recurses; the Node fallback mirrors folderList/recursion/target. Missing/wrong passcode now gets a clear message; `InvalidSessionKey`/`invalid accessToken`/HTTP 200 business failures map to login expired.
- **QR UI state machines**: Quark/Xunlei `QrLoginPanel` keeps polling in waiting/scanned, tolerates 3 poll failures, poll timeout 15s→30s, isolates in-flight poll/start/cancel by session sequence (no double-click/cancel/stale overwrite), shows account on success; Baidu waiting/scanned merges and keeps the QR image; Tianyi bridge `visibilitychange hidden` only pauses polling instead of `stopQrSession` (switching windows/Steam overlay no longer kills the QR), serial polling prevents stacking; Tianyi account page adds "扫码登录天翼云盘" (external login bridge) and refreshes state on return; QR image MIME is sniffed by magic (PNG/JPEG/GIF/WebP; PNG was labelled image/jpeg).
- **Download scheduling**: new `download_selection.py` centralizes folder-share selection (PS3 `openpath=CH097` collects descendants, PC without openpath takes all leaves, Quark walker fallback only when there are no leaves); plan/tasks preserve relative paths and aria2 `out`, duplicate basenames no longer collide; pre-existing same-name packages/`.aria2` are quarantined back up before `continue=true` reuse (prevents corrupted archives); direct-link 400/401/403/errorCode 22/24 triggers one automatic relink (`_readd_task_download`), updating Cookie/UA/Referer via `changeOption`; aria2 headers strip CR/LF, empty Cookie omitted, non-http(s) URLs rejected; failed `retry_task` keeps progress; failures/abandoned retries best-effort clean Baidu/Quark temporary transfers; `prepare_install`/`start_install` RPC plans are redacted (`share_ctx` drops `_authorization`/`_cookie`/`_credentials_updated`/refresh_token/access_token).
- **Windows 0.12.37 helper P0**: `action=login` set `globals()["emit"]=redacting_emit` while `redacting_emit` itself called `emit(data)` → infinite recursion → Tianyi QR login always failed with `maximum recursion depth exceeded`, not even emitting `starting`. Fixed emitter injection + Tianyi QR mock tests. Requires rebuilding `cloud-helper` to take effect (Windows CHANGELOG / docs/CLOUD_HELPER_REBUILD.md); with the old helper Electron falls back to browser login for Tianyi. Windows also fixes: UTF-8 chunk-boundary corruption via StringDecoder, cloud-auth cookie restore URL per cookie domain (0.12.37 sessionData move rejected passport.baidu.com/open.e.189.cn subdomain cookies), Baidu Cookie header STOKEN de-duplication, target_name/UA/Referer in Tianyi/Baidu helper downloads.
- **Hardening after independent review**: Xunlei refresh_token is now bound to manual credentials/logout (save/clear clear refresh; snapshot before refresh in retry/health checks so stale results never overwrite new credentials or resurrect a logged-out account; tasks no longer persist refresh_token); restore/task `params` JSON strings now parse `trace_file_ids`; RPC plans use a strict whitelist (no `bdstoken/stoken/pass_code_token/randsk/sekey/refresh_token/access_token/...` to the frontend); quarantined old files are restored on task-creation failure; `file_id` fallback names/relative paths are sanitized with a `local_path` containment assertion; share truncation is reported via `plan.warnings`; Tianyi prepare/start timeouts 30s → 90s/120s (refresh tasks after timeout), Baidu QR poll 45s → 70s; Baidu JS-literal parser uses balanced-brace matching (skips prefix arrays).
- **Tests**: full pytest **4983 passed / 10 skipped**; new UI harnesses: QR login 129 checks, Baidu QR 104, Tianyi bridge 50; `tsc --noEmit` 0, `ruff check .` pass; Windows Node **12/12 suites 106/106**, helper Python 5/5.
- **Not verified / boundaries**: real-account QR scan/exchange/transfer/large downloads and Steam Deck hardware smoke are still unverified (Deck offline); Windows helper rebuild still needs a real Windows smoke; PS3 folder-format (`PS3_GAME/USRDIR/EBOOT.BIN`) extraction is still unsupported by `emulator_manager.find_rom_file` (only .iso/.pkg/.elf/.self; pre-existing gap, unchanged).

## v0.58.31

- **FreedeckCY backup restore path invalidation (R1)**: after generating a restore plan, editing the "backup path" previously only updated the draft — the old plan stayed executable and the backend only failed after both confirmations with a plan/bundle mismatch. Changing the path now clears `backupPlan`, inspect results and errors/results, shows "The backup path changed; regenerate the restore plan." and disables "Execute restore…" until a plan is regenerated for the new path (same-value callbacks are ignored, edits during a busy restore are ignored, and no misleading notice is shown without a plan). Added a backup harness scenario (411→466 checks) and a static contract.
- **Game Mod area stale-response guard (R4)**: the Mod list, loader, dependencies, game update, loader backups, native mods, config files and auto update check loaders in `GameModSection` now share `isCurrentModSectionRequest` (per-loader sequence + mounted + current game + current installed state). Late responses (data or errors) after switching games, uninstalling, reinstalling, refreshing or unmounting are discarded without setState; game/installed changes invalidate in-flight requests and clear stale state before the auto-load effects issue new requests. Added three out-of-order response harness scenarios (364→575 checks, including a `stateUpdatesAfterUnmount` counter) and static contracts.
- **Modal dismiss improvements (R5)**: extracted `useFdcModalEscape(rootRef, onClose)` (ownerDocument first, window fallback, ignored inside input/textarea/select/contentEditable, registered/unregistered on mount/unmount with cleanup; stacked modals close only the topmost one and a mounted host `FdcConfirmModal` blocks underlying close so edits are not lost); Steam Workshop, Thunderstore / GameBanana / Nexus markets, the Thunderstore install confirm, Mod config editor, shared-profile share/preview, SaveVault restore plan and cloud-save conflict modal all reuse it (passing `undefined` while busy). `ModConfigEditorModal` now has an always-visible top "Close" button at the end of the title row (`marginLeft:auto`, 44px top safe area so the Steam top bar cannot cover it) while keeping the bottom close, guarded by `closeModal`'s `busyRef`. Added an editor dismiss harness scenario (+39 checks) plus a stacked-Escape scenario (+14 checks) and updated the modal dismiss static contracts (14→26 tests).
- **Steam Workshop error / status text in English (R3)**: local timeout / fallback / AppID validation / save-clear status strings are translated in en mode through the `steamWorkshopUiText()` allowlist; backend dynamic Chinese errors (`status.error`, non-empty `listing.message`, detail warnings, etc.) are kept verbatim and never machine-translated, with `data-fdc-i18n-skip` kept on the nodes. i18n harness 42→60 checks, a new English Workshop scenario (+49 checks) and static contracts.
- **Synced Web 1.85.2 (pending deployment) `missing_pwd` health status**: added `missing_pwd` to `catalog_health_client.HEALTH_STATUSES` so the old whitelist no longer drops it; the detail health label explicitly maps it to "Missing passcode" (red risk source, not healthy), auto-pick skips it and switches to a healthy source, and genuinely unknown statuses still degrade to "Not checked"; added the en entry `Missing passcode`. New backend whitelist/normalization tests, UI static contract and a link_health harness scenario (280→303 checks).
- Not fixed: R2 (i18n `originalText` WeakMap re-injecting old text after en→zh) — it needs a real DOM / MutationObserver test environment; pre-existing v0.28 logic with medium-high risk, left for a dedicated jsdom follow-up.
- Tests: full pytest **4789 passed / 10 skipped** (Python 3.12.14; baseline 4768 + 21); `tsc --noEmit` 0; rebuilt `dist/index.js` and repackaged the x86_64 / arm64 zips.

## v0.58.30

- **FreedeckCY audit fixes (i18n)**: the first backup-restore confirmation in English no longer mixes Chinese warning fragments ("目标File已存在", "Target Folder已有 2同名File"); added full-sentence numeric template and English dictionary entries.
- **Steam Workshop result titles**: result rows never rendered the Mod title (only detail did); title is now shown at the top of each result row.
- **Steam Workshop request races**: a new search/page now invalidates stale detail responses (no late detail overwrite / stuck "loading detail"); clearing the Key invalidates in-flight list/detail requests; added a stale-response harness scenario.
- **FooterLegend action descriptions i18n**: the `onCancelActionDescription` strings added in 0.58.29 stayed Chinese in English mode; 12 spots now use `fdcUiText`; added static test.
- Tests: i18n harness 31→42 checks, mod_config harness 336→364 checks, plus static contracts; **4768 passed / 10 skipped** on Python 3.12 and 3.14.

## v0.58.29

- **FreedeckCY Steam Workshop modal can now be closed**: the `SteamWorkshopModal` root Focusable now has `onCancel: onClose` + `onCancelActionDescription: "关闭"` (B/Back closes); an always-visible "关闭" button was added at the end of the header row (`marginLeft:auto`; the bottom close is kept); the root reserves 44px top padding so the Steam 40px top bar no longer covers the header/top close; a window `keydown` Escape fallback was added (useEffect cleanup; ignored inside INPUT / TEXTAREA / SELECT / contentEditable so TextField/IME input is unaffected).
- **Other standalone market / config modals get `onCancel`**: Thunderstore install confirm, Thunderstore / GameBanana / Nexus markets, the Mod config editor, shared-profile share/preview, SaveVault restore-plan and cloud-save conflict modal roots now forward `onCancel` (busy states keep the original disabled semantics; the Mod config editor reuses `closeModal`'s busy guard), so B/Back can dismiss them.
- Added `tests/test_modal_dismiss_ui.py` (13 static contract tests) and a Steam Workshop dismiss scenario in `tests/ui/mod_config_harness.cjs` (+24 checks, 336 total) covering the top close / Escape fallback / cleanup / other market modals.
- Verified on a Steam Deck: on 0.58.29 the Steam Workshop top close is visible on the first screen and closes the modal; Escape / onCancel also close it; the 0.58.28 fixes (eyebrow casing, Chinese confirm dialog, uninstalled Mod area) show no regression.
- Full pytest on Python 3.12.14 and 3.14.11: **4767 passed / 10 skipped**; rebuilt `dist/index.js` and repackaged the x86_64 / arm64 zips.

## v0.58.28

- **Detail eyebrow brand casing fix**: `.fdc-detail-eyebrow`'s `text-transform: uppercase` displayed "FreedeckCY 游戏库" as "FREEDECKCY 游戏库"; removed uppercase and changed letter-spacing 1.4px → 0.6px.
- **Chinese-mode confirmation modal i18n fix**: `translateString()` now checks the current language first (dictionary lookup only in `en` mode; pass-through otherwise), fixing ConfirmModal / showModal titles, descriptions and buttons that were translated to English or mixed Chinese/English in Chinese mode (e.g. the backup restore "确认执行备份恢复？" dialog: English title/description/Cancel, Chinese 继续). English mode is unchanged.
- **Uninstalled-game Mod area fix**: when the game is not installed, the Mod list / Mod config files are no longer requested (no red "Failed to load Mod list: game not installed" + retry and no "No mods yet" empty state); only friendly hints are shown and the "Show Mod config files" button is hidden. Requests resume after installation. Installed-state list / editor / error-retry behavior is unchanged.
- Added `tests/ui/i18n_language_harness.cjs` (31 checks), an uninstalled Mod-section harness scenario (25 checks) and static contract tests.
- Docs synced to Web **1.84.0** (bundled link-health checker / server-side link-health scheduling); full pytest on Python 3.12.14 and 3.14.11: **4754 passed / 10 skipped** (+3 vs. 0.58.27); rebuilt `dist/index.js` and repackaged the x86_64 / arm64 zips.
- **Steam Deck device regression (0.58.27 → 0.58.28)**: re-verified library, search, detail page, link-health tags, all 8 settings tabs, backup & migration and Mod area hints on SteamOS 3.9.8 / Decky Loader 4.0.0; 0.58.28 confirmed on-device with the corrected eyebrow casing and complete Chinese modal text.

## v0.58.27

- **User-visible brand unified as `FreedeckCY`**: QAM title / settings and library headings, all toast and panel titles, the web library and login bridge pages, diagnostics bundle title, `plugin.json` / `package.json` descriptions, and README / docs / CHANGELOG display text now use `FreedeckCY`. The `plugin.json` `name`, `manifest.name` in `src/index.tsx`, the `name` returned by `definePlugin`, and the self-update `utilities/install_plugin` name argument are now `FreedeckCY` (`author` / `tags` / `image` unchanged).
- **Technical identifiers unchanged**: repo name/URL `hulong1989/freedeckCY`, `FREEDECKCY_*` / `FREEDECK_*` environment variables, Python modules/functions, data dirs such as `~/.local/share/freedeckCY`, cloud-save root `freedeckCYCloudSaves`, backup format `APP_NAME="freedeckCY"`, `freedeckCY` UA / protocol keys / launch token, `/freedeckcy/*` routes, `freedeckcy.*` localStorage key, zip top-level dir `freedeckCY/`, release asset names `freedeckCY-v*.zip`, plugin directory `freedeckCY`, and script/test filenames stay as-is.
- **Decky Loader identity and one-time upgrade note**: Decky Loader keys plugins by `plugin.json` `name`; `plugin_directory` stays `freedeckCY`, so existing settings/data directories are untouched. **Upgrading from ≤v0.58.26**: the old in-plugin "Install update" still calls `utilities/install_plugin` with the old name `freedeckCY`; after extracting the new zip Decky cannot find a plugin with that name (the old plugin was uninstalled and the new files are already on disk). **Restart/reload Decky Loader**, or use "Developer → Install plugin from file" with the v0.58.27 zip and restart Decky Loader once afterwards. Starting with v0.58.27 the self-update passes the new name, so later updates are unaffected.
- Added `tests/test_brand_display_name.py` (8 brand-consistency tests: identity consistency, plugin directory/zip top level still `freedeckCY`, data paths/env/UA/routes/localStorage preserved, no accidental uppercase technical IDs, CHANGELOG/README upgrade note); updated old-brand assertions and the Decky 4 compatibility harness.
- Full pytest on Python 3.12.14 and 3.14.11: **4751 passed / 10 skipped**; `dist/index.js` rebuilt.

## v0.58.26

- **Decky Loader 4.0 / new ESModule Steam client adaptation**: frontend dependencies upgraded to `@decky/ui 5.0.4` and `@decky/api 1.2.0`; loader API still connects with v2 (compatible with both Decky 3.3.1 and 4.0.0); 18 `DFL.*` exports/nested members statically audited; safe fallbacks for missing/empty `staticClasses` and `gamepadTabbedPageClasses` plus title fallback; `dist/index.js` rebuilt.
- **SteamOS 3.9.8 / Python 3.14 compatibility**: Decky 4.0.0 bundles Python 3.14.8; both Python 3.14.11 and 3.12.14 pass **4743 passed / 10 skipped**; fixed `asyncio.iscoroutinefunction`, aiohttp 3.14 bare-function route and AppKey warnings; CI now runs a 3.12 + 3.14 matrix.
- **Decky Plugin Store engineering adaptation**: added 1280×720 store banner `docs/store-banner.png` and `plugin.json` image; corrected LICENSE copyright; added `THIRD_PARTY_NOTICES.md`, `docs/STORE_SUBMISSION.md`, `scripts/check_store_compatibility.py` (22 PASS / 7 WARN / 0 FAIL); moved `backend/` to `py_modules/node_fallback/` (Decky CLI 0.0.7 rejects a custom backend without Dockerfile); removed `defaults/defaults.txt`; added `store_paths.py` for the store's flattened defaults layout.
- **Store blockers (unresolved, NO-GO)**: piracy content compliance, AI/LLM clause, missing aria2/7zz runtime in store builds, missing aria2 GPL text, etc.; **no PR submitted and no review passed** — see `docs/STORE_SUBMISSION.md`.

## v0.58.25

- **Link health integration**: download sources in game details now show health tags (OK / passcode unverified / possibly dead / untested / checking) with the last check time; admin error details are never shown.
- **Prefer healthy sources**: after health data loads, if the default source may be dead and another is ok/alive_pwd_unverified, the first healthy source is selected automatically (never after the user manually picks one); picking a risky source shows a hint with a healthy alternative; untested sources do not switch, and manual installs remain allowed.
- New `get_tianyi_catalog_link_health` callable and backend health client (public read-only `/api/catalog/link-health`, 5-min cache / 45s failure cache, LRU 200, up to 12 provider lookups).
- 77 new tests (64 backend + 13 UI) and a 280-check Node harness; 4675 passed / 10 skipped.

## v0.58.24

- **Backup restore 2.0**: after generating a read-only restore plan, users can now execute the restore with two confirmations (plan summary → final confirm), see restored/new/overwritten/skipped counts, bytes, warnings and rebuild-required items; failures are shown verbatim and can be retried.
- New **Overwrite existing files** toggle (off by default): when off, restore only adds missing files and skips existing ones with a clear warning; toggling clears the old plan and requires regenerating it; execution always follows `plan.overwrite`.
- Confirmation shows target state directory, conflicts/warnings, irreversibility and automatic rollback on failure; all actions disabled while busy; backup archives are never deleted automatically.
- Fixed the task page `loadDownloadQueue` effect dependency loop (`queueBusyRef` re-entry guard), loading once per mount.
- 4598 passed / 10 skipped.

## v0.58.23

- **Mod config editor**: discovers BepInEx/config, SMAPI Mods/*/config*.json, MelonLoader Preferences, SKSE Plugins, ReShade.ini and more; the Mod section now lists config files with view/edit/save/restore-latest-backup.
  - Validates JSON / BepInEx cfg syntax, UTF-8, 1MB limit, path/symlink safety; backs up before writing to `mods/<game>/config_backups/` (keeps 10), atomic replace and preserves mode.
  - Four new callables: `list_tianyi_game_mod_configs`, `read_tianyi_game_mod_config`, `save_tianyi_game_mod_config`, `restore_tianyi_game_mod_config_backup`.
- **Automatic mod update check**: checks once after opening the Mod section (5-minute cache/session TTL), fails silently, never auto-updates; manual check/retry remains; shows checking/checked and updatable badges.
- **Fix GameModSection TDZ crash**: `canManage` was referenced in a `useCallback` dependency before declaration, causing a first-render ReferenceError (Mod section load failure).
- **Nexus hints**: only Nexus archive download links are supported; page links are rejected early with a hint to use a direct link; copy updated.
- 4588 passed / 10 skipped.

## v0.58.22

- Page size setting now takes effect: the library reads `settings.page_size`, clamped to 20–100 (20/30/50/80/100), removing unreachable 150/200; backend store defaults to 30 and caps at 100; first request falls back to 30 on read failure.
- i18n dynamic templates: fixed `translateString` matching order (exact/raw full-width phrase → regex → normalized exact → phrase fallback), added templates for market installs, save restore, backup export, update prompts, uninstall confirmations, pagination; removed malformed/duplicate entries; English dynamic templates have zero Chinese leftovers (2809 vectors).
- Confirm modals are translated in English mode via `FdcConfirmModal`/`showFdcModal`.
- Community, save snapshot/Web save and launch-profile detail sections now have independent error boundaries.
- 4463 passed / 10 skipped.

## v0.58.21

- QAM settings RPC now forwards `auto_restart_steam` / `auto_check_updates`; HTTP settings adds `catalog_url` / `community_nickname`; background update checks can be toggled at runtime without a restart.
- Web Save Vault cross-device restore no longer trusts cloud `manifest.base`; maps to the current device's save roots, validates manifest `game_id`, target paths/symlinks and zip entry/total-size limits (5000 entries / 1 GiB / 256 MiB per file).
- TLS downgrade is off by default: certificate errors in GitHub update and Baidu QR no longer auto-skip verification (explicit env only); Baidu OpenAPI uses the bundled CA; behavior tests added.
- Release alignment: GitHub and Web update manifest both use the Node-free runtime package (`RUNTIME_ONLY=aria2,7z`).
- 4448 passed / 10 skipped.

## v0.58.20

- Cloud save restore now previews per-file conflicts and supports overwrite, skip, or keep both (cloud copy with UTC suffix).

## v0.58.19

- Unified TLS/CA across cloud login/download, emulator assets, mod markets, cloud saves and covers using the bundled cacert.pem; self-check now reports TLS CA and Quark connectivity.

## v0.58.18

- Fixed Quark QR login failing on SteamOS certificate chains: QR/Baidu sessions now use the bundled CA, and aria2 downloads prefer the bundled cacert.pem.

## v0.58.17

- Added an error boundary around GameModSection so a mod-section render failure shows a localized error and retry instead of crashing the whole Steam game detail page; hardened array normalization.

## v0.58.16

- Baidu download token failures now return actionable login/security errors, with an HTML fallback to extract bdstoken.

## v0.58.15

- Fixed emulator installs failing when openpath is empty: automatically pick a platform ROM or archive from the share, prioritizing title matches.

## v0.58.14

- Fixed the bundled offline catalog seed not taking effect (empty game library) by updating GameCatalog.csv_path before loading the restored seed.

## v0.58.13

- Installed mods now support update checks and one-click updates across Thunderstore/GameBanana/Nexus, with progress, failure details and a 5-minute cache.

## v0.58.12

- Added native Steam Workshop browsing: Web API key setup, app id detection/manual entry, search/pagination/details; subscription/download stays in the Steam client.

## v0.58.11

- Added native Nexus Mods browsing: API key setup, game matching, latest/trending/updated lists, keyword filtering, details/files, and Premium direct-download installs.

## v0.58.10

- Tianyi downloads: classify HTTP 400 `response status is not successful` as an expired login and prompt re-login; Windows refreshes the direct URL once before retrying.

## v0.58.9

- Added Nexus Mods search and Steam Workshop shortcuts in the mod market.

## v0.58.8

- Added the GameBanana mod market: game auto-match, search/pagination, details/file selection, NSFW filtering and one-click install alongside Thunderstore.

## v0.58.7

- Fixed QR-login/local Web port conflicts: when the preferred port is busy, automatically pick and persist a nearby free port instead of failing.

## v0.58.6

- Thunderstore one-click dependency install: recursive dependency tree, topological ordering, cycle/depth guards, installed/version handling, failure details and progress.

## v0.58.5

- Added the Thunderstore mod market: community auto-match, search/pagination, details/versions, dependency display, and one-click download/install into the existing mod manager.

## v0.58.4

- Web account/save-vault default base URL is now derived from the built-in catalog URL instead of a hard-coded server address.

## v0.58.3

- End-to-end redaction: QR sign-in logs, error messages and RPC status never expose cookies/authorization/tokens; repository docs now redact server/admin/contact details.

## v0.58.2

- Added Quark and Xunlei QR sign-in: QAM shows the QR code, polls scan status, and stores Cookie/Authorization on success; manual credentials remain available.
- Bundled pure-Python SVG QR generation (no Pillow dependency).

## v0.58.1

- Added Xunlei Drive (pan.xunlei.com) downloads: anonymous public shares, folders/pagination, direct URLs, optional Authorization/Cookie for restricted shares.
- Settings page adds Xunlei credential save/check/clear.
- Catalog, submissions, install plans, tasks and diagnostics support the xunlei provider.

- The repository no longer syncs CSV game catalogs; runtime fetches the Web catalog, and CI/Release no longer validate a local CSV.

## v0.58.0

## Quark Drive install chain

- Added Quark share parsing, transfer, direct URL and post-install cleanup (`quark_client.py`).
- Settings page adds Quark manual cookie sign-in, health/capacity check and clear.
- Catalog, submissions, install plans, task retry, diagnostics and provider fallback support `quark`.
- Quark tasks persist a compact share_ctx (files/saved_fids) without direct URLs or cookies.
- Transferred `/freedeckCY` files are cleaned after successful install; failures only warn.

## Web account and per-game cloud saves

- Added plugin sign-in/sign-out with the FreedeckCY Web account.
- Each game's Save Vault now uploads the latest snapshot to the cloud and restores cloud saves.
- Cloud restore creates a `*.freedeckcy-bak-*` safety backup before overwriting.
- Stable mapping from plugin game_id to the Web save-vault game_id (64-char safe ID).
- Token stored in a separate 0600 file and never logged; backup export still strips credentials.

## Covers

- Bulk-filled Web catalog covers from Steam CDN, SteamGridDB, libretro GitHub proxy and generated fallbacks.

## Tests

- Quark client/integration, Web sync client/flow and UI i18n regressions pass.

# Changelog (English)

> English summary of recent releases. The full historical changelog is in [CHANGELOG.md](CHANGELOG.md).
> [中文](CHANGELOG.md) | English

## v0.47.0

### P1.4 Node dependency MVP: pure-Python cloud upload / share resolver + optional node-free packaging

- New `py_modules/cloud_crypto.py`: stdlib-only AES-128-ECB (PKCS#7), RSA PKCS#1 v1.5, MD5, JS-compatible `md5Signature`, HMAC-SHA1; validated against NIST/RFC vectors and Node output.
- New `py_modules/tianyi_cloud_upload.py`: pure-Python Tianyi OpenAPI, slice upload/commit, list-versions and download flows (signature headers, AES params, RSA key exchange, 10 MB slices, sliceMd5).
- New `py_modules/tianyi_share_resolver.py`: pure-Python share resolution with the JS-compatible envelope; Node remains a read-only fallback.
- `tianyi_client.py` adds `FREEDECKCY_CLOUD_IMPL=auto|python|node`: `auto` prefers Python and falls back to Node only when Python is unavailable; write actions never retry Node on business errors.
- `diagnostics_flow.py` reports a missing Node runtime as `warn` (when Python is active) instead of `fail`.
- `make runtime RUNTIME_ONLY=aria2,7z` / `scripts/fetch_runtime.sh --only aria2,7z` can skip Node; the default package still includes Node for rollback.
- New `docs/CLOUD_UPLOAD_PROTOCOL.md`, `tests/test_cloud_crypto.py`, `tests/test_cloud_upload_py.py`, `tests/test_share_resolver_py.py`, `tests/test_cloud_impl_switch.py`, `tests/test_packaging_runtime.py`.
- 2951 → **3213 tests**; the next step is switching the default runtime/Release build to node-free.

## v0.57.0

### Update-check result notification

- The QAM main poll now consumes the new `installed_updates` panel field; when the background check finds updates it shows one toast: "Found N games with updates — open the Installed tab."
- The same `updated_at + count` is shown once to avoid poll spam; manual checks trigger it too.
- Added English dictionary entries for the new copy.
- 3408 tests (UI/notification-only release, no new tests).

## v0.56.0

### Periodic installed-game update checks

- New `auto_check_updates` setting (default on): after a 45-second warm-up and every 6 hours the service calls `check_installed_updates()` in the background, baselining legacy records and refreshing the update count.
- Panel state gains `installed_updates`: `{count, checked, updated_at, message}` for QAM/local pages.
- New QAM Settings → Install behavior toggle "Auto-check game updates"; when off only the manual "Check for updates" action runs.
- Background failures only log and never block startup/panel; the task is cancelled in `shutdown()`.
- New `tests/test_auto_update_check.py` (4 cases).
- 3404 → **3408 tests**.

## v0.55.0

### Installed-game update detection + one-click update

- New `TianyiInstalledGame.catalog_signature`: deterministic sha256 over catalog game_id/title/down_url/pwd/platform/size_bytes/openpath/server/steam_appid; written at install finalize and scan backfill.
- New `check_installed_updates()`: signature change reports an update; legacy records are baselined on first check without false positives; missing catalog rows are skipped.
- New `update_installed_game(game_id)`: reuses the reinstall pipeline, overwrites the install and refreshes the baseline; tasks go to the native task center.
- New RPC `check_tianyi_installed_updates` / `update_tianyi_installed_game`, HTTP `GET /api/tianyi/installed/updates` / `POST /api/tianyi/installed/update`.
- Native library Installed tab gains an update badge, per-game Update, Update All and a confirmation dialog (overwrite/save-preservation notes).
- +26 +22 +15 offline tests covering signatures, baselines, view fields, RPC/HTTP and UI contracts.
- 3337 → **3404 tests**.

## v0.54.0

### Security hardening: opt-in catalog HTTP + node-free release checks

- `POST /api/tianyi/catalog/import` and `/catalog/rollback` now return 403 by default; set `FREEDECKCY_ALLOW_CATALOG_HTTP=1` explicitly to enable them. The native QAM settings path uses RPC and is unaffected.
- `scripts/check_release.py` gains `--allow-no-node` to validate node-free runtime/release zips; with `--zip` it no longer requires node entries. Default behavior still requires node.
- New/extended tests: HTTP default 403, forwarding when enabled, node-free zip pass/reject paths.
- 3337 → **3341 tests**.

## v0.53.0

### i18n full-width punctuation normalization + release-required cloud modules

- English mode now normalizes full-width punctuation in interpolated templates (`（）「」；！？、`) to ASCII, avoiding mixed output like “Download list（3）”; Chinese source text is unchanged.
- Release zip validation now requires the three pure-Python cloud modules (`cloud_crypto.py`, `tianyi_cloud_upload.py`, `tianyi_share_resolver.py`), so a node-free package cannot silently lose the cloud implementation; the explicit “no node directory” assertion remains.
- New `tests/test_release_hardening.py` (2 contract tests).
- 3335 → **3337 tests**.

## v0.52.0

### P2 wrap-up: i18n dictionary completion, catalog import hardening, cloud self-check, node-free CI

- English dictionary completion: +141 mappings (49 static UI + 92 interpolated phrases); under the `translateString` simulation 1000/1000 static Chinese literals translate and leftover Chinese in dynamic templates drops from 60 to 1; new `tests/test_i18n_coverage.py` covers structure/merge/fallback/wiring.
- Catalog import/rollback hardening: reject source==target (including symlink/hardlink), unique backup names with 5-file retention, ignore symlinked backups, order rollbacks by filename timestamp, restore the old catalog if reload fails, atomic meta writes; +27 offline tests.
- Cloud upload: new real-HTTP mock E2E (upload/slice/commit/list/download 26-request sequence) and fixed-vector protocol tests; CI gains a node-free package job using `scripts/verify_no_node_package.py` to verify zip structure and run an offline smoke with no node on PATH.
- New `cloud_impl` diagnostic: reports implementation switch, pure-Python module importability, Node availability/need; missing Node is warn under auto/python.
- Docs synced for catalog import/rollback, auto-restart, i18n and node-free releases.
- 3235 → **3335 tests**.

## v0.51.0

### P2-6 catalog rollback

- New catalog rollback: picks the latest `catalog.csv.bak-<timestamp>`, validates it, atomically restores and reloads; keeps a `before-rollback` copy of the current catalog.
- Remote catalog updates now also keep a backup before replacing, so both manual import and remote update can be rolled back.
- QAM Settings → Paths → Game catalog adds "Roll back to previous catalog"; also exposed as `rollback_tianyi_catalog` RPC and `POST /api/tianyi/catalog/rollback`.
- 3 new rollback tests (no backup, corrupt backup, successful restore).
- 3232 → **3235 tests**.

## v0.50.0

### P2-6 manual local catalog CSV import

- Manual import of a local catalog CSV: validates header/down_url domain/duplicate game_id → backs up the old catalog → atomically replaces it → reloads immediately.
- Default packaged catalog behavior is unchanged; failures leave the old catalog intact and successful imports keep a `catalog.csv.bak-<timestamp>` backup.
- New QAM Settings → Paths → Game catalog path field and "Validate and import" button; also exposed as the `import_tianyi_catalog_csv` RPC and `POST /api/tianyi/catalog/import`.
- New `tests/test_catalog_import.py` (6 cases).
- 3226 → **3232 tests**.

## v0.49.0

### ROADMAP 9.3: optional auto-restart of Steam after install

- New `auto_restart_steam` setting (default off): after a successful install writes the Steam shortcut, the existing `_restart_steam_best_effort()` runs after a 3-second delay so the new game is visible without a manual restart.
- Default off with an explicit warning to avoid interrupting games/downloads; the background task is best-effort and never fails the install.
- New toggle in QAM Settings → Install behavior; wired through HTTP, panel state and state.json.
- New `tests/test_auto_restart.py` (5 cases).
- 3221 → **3226 tests**.

## v0.48.0

### P1.4 complete: node-free Release by default (55.8 MB → ~10.9 MB)

- GitHub Release packaging now defaults to `RUNTIME_ONLY=aria2,7z`: the zip no longer bundles the ~90 MB Node runtime, shrinking the default package from ~55.8 MB to about **10.9 MB**.
- Cloud upload/list/download/share resolution use pure Python by default; `FREEDECKCY_CLOUD_IMPL=auto|python|node` still allows switching, and local/fallback builds can keep Node.
- The release workflow requires aria2c/7zz and explicitly rejects a node directory, preventing accidental re-bundling.
- `make runtime` keeps its local default (aria2+7z+node) for development and comparison; the main CI still smoke-tests the Node runtime.
- 3213 → **3221 tests** (new release-workflow node-free contract test).

## v0.46.0

### P0 refactor, phases 4D/4E/4F: local import, profiles, Save Vault

- New `local_import_flow.py` (`LocalImportFlowMixin`, 14 methods / 571 lines): local scan/import, shortcut creation, feature state/backup path helpers.
- New `profiles_flow.py` (`ProfilesFlowMixin`, 31 methods / 971 lines): game Profile CRUD/apply, install-time overrides, shared profiles and ratings.
- New `save_vault_flow.py` (`SaveVaultFlowMixin`, 15 methods / 714 lines): Save Vault snapshot index, backup export/inspect/restore plan.
- `tianyi_service.py` drops from 3,123 to **1,004 lines** (−2,118); the base list gains three mixins while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- **P0 goal achieved**: the main file is below 1,500 lines and every business domain is mixin-based; new `tests/test_phase4_final_mixins.py` (4 contract tests).
- 2931 → 2941 tests (Linux CI).

## v0.45.0

### P0 refactor, phases 4A/4B/4C: tasks, installed, playtime/library

- New `tasks_flow.py` (`TasksFlowMixin`, 24 methods / 725 lines): task persistence/recovery/quarantine/refresh and pause/retry/diagnose/cleanup RPC.
- New `installed_flow.py` (`InstalledFlowMixin`, 14 methods / 699 lines): installed record/list/launch/verify/health/repair/reinstall/scan/open folder.
- New `playtime_flow.py` (`PlaytimeFlowMixin`, 10 methods / 539 lines): play sessions/action callback/library stats/aggregation.
- New `library_flow.py` (`LibraryFlowMixin`, 7 methods / 112 lines): favorite/hidden/recent/my-games.
- `tianyi_service.py` drops from 5,027 to 3,123 lines (−1,904); the base list gains four mixins while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- `_format_playtime_seconds` moved to `service_common.py`; test patch targets for tasks/installed/playtime/library migrated.
- **Web integration**: confirmed the plugin default catalog URL points to `https://<your-freedeckcy-server>/catalog.csv` and its signature verifies (7,084 rows). The live `/api/update/latest` still serves v0.36.0, so update checking now prefers a newer self-hosted manifest and otherwise falls back to GitHub, preventing a stale web manifest from hiding newer releases.
- New `tests/test_phase4_flow_mixins.py` (4 contract tests) and update-fallback tests.
- 2913 → 2931 tests (Linux CI).

## v0.44.0

### P0 refactor, phases 3B/3C/3D: login, catalog/cover, panel

- New `login_flow.py` (`LoginFlowMixin`, 33 methods / 973 lines): login URL/state, Baidu web QR/OpenAPI, Tianyi QR login and capture start/stop.
- New `catalog_flow.py` (`CatalogFlowMixin`, 13 methods / 398 lines): catalog load/update signature/update RPC.
- New `cover_flow.py` (`CoverFlowMixin`, 19 methods / 738 lines): cover cache, Steam cover resolution, ProtonDB/HLTB.
- New `panel_flow.py` (`PanelFlowMixin`, 7 methods / 245 lines): panel refresh windows/cache invalidation/task-center aggregation.
- `tianyi_service.py` drops from 7,232 to 5,027 lines (−2,185); the base list gains four mixins while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- `_format_hours_value` moved to `service_common.py`; `PANEL_POLL_MODE_IDLE` is re-exported from `panel_flow`; login/catalog test patch targets migrated.
- Fixed the flaky scheduling race in `test_post_process_exception_stays_pending_then_retries` (wait for the previous job to drain before backoff retry); 5/5 stable runs.
- New `tests/test_login_flow_mixin.py` (5) and `tests/test_catalog_cover_panel_mixin.py` (6) contract tests.
- 2894 → 2913 tests (Linux CI).

## v0.43.0

### P0 refactor, phase 3A: extract login capture

- New `login_capture_flow.py` (`LoginCaptureFlowMixin`, 29 methods / 1,177 lines): QR login state-machine primitives, Cookie capture (CDP / Cookie DB), capture loop, local-web probing.
- `tianyi_service.py` drops from 8,347 to 7,232 lines (−1,115); the base list gains `LoginCaptureFlowMixin` while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- `LocalWebNotReadyError` moved to `service_common.py` with a main-module re-export; 9 capture constants moved to the new module.
- New `tests/test_login_capture_flow_mixin.py` (5 contract tests).
- 2886 → 2894 tests (Linux CI).

## v0.42.0

### P0 refactor, phase 2B: extract cloud saves

- New `cloud_save_flow.py` (`CloudSaveFlowMixin`, 16 methods / 722 lines): upload state machine, auto-upload/gamewatch, fingerprint, 7z packaging + manifest, upload task body.
- New `cloud_save_restore_flow.py` (`CloudSaveRestoreFlowMixin`, 13 methods / 996 lines): restore state machine, cloud version list, restore plan/apply, emulator restore plan.
- New `cloud_path_flow.py` (`CloudPathFlowMixin`, 26 methods / 1,195 lines): path/Proton/time parsing, legacy backup migration, manifest parsing, candidate discovery, download/extract, restore targets and copy plan.
- `tianyi_service.py` drops from 11,103 to 8,347 lines (−2,756); the base list gains three Cloud mixins while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- The 10 `CLOUD_SAVE_*` constants live in their consuming modules; `CLOUD_SAVE_DATE_FORMAT` / `CLOUD_SAVE_SCAN_MAX_DEPTH` / `CLOUD_SAVE_INSTALL_FALLBACK_DIRS` remain re-exported by the main module; four cloud test patch targets migrated.
- New `tests/test_cloud_save_flow_mixin.py` (7 contract tests).
- 2871 → 2886 tests (Linux CI).

## v0.41.0

### P0 refactor, phase 2A: extract install/uninstall

- New `install_flow.py` (`InstallFlowMixin`, 27 methods / 1,085 lines): uninstall preview/execute, install entry/plan/task creation, group recovery and post-process backoff, post-process scheduling, preflight checks.
- New `install_post_flow.py` (`InstallPostFlowMixin`, 26 methods / 1,132 lines): install lock/root, post-process download finalization, archive verification/redownload, staging extraction/merge, executable discovery, Steam/emulator registration.
- `tianyi_service.py` drops from 13,226 to 11,103 lines (−2,123); the base list gains `InstallFlowMixin` / `InstallPostFlowMixin` while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- `service_common.py` gains 13 symbols (`_describe_exception` / `_now_wall_ts` / `_dir_size_bytes` / `_format_size_bytes` / `_disk_free_bytes` / `_is_terminal` / `_share_provider` / share-URL helpers / `ArchiveRepairScheduled` / `InstallRetryable`); constants live in the consuming modules and are re-exported.
- 32 module-level patch targets migrated to `install_flow` / `install_post_flow`; new `tests/test_install_flow_mixin.py` (6 contract tests).
- 2859 → 2871 tests (Linux CI).

## v0.40.0

### P0 refactor, phase 1C: extract Diagnostics + Storage

- New `diagnostics_flow.py` (`DiagnosticsFlowMixin`, 16 methods / 660 lines): diagnostics collection/self-check/bundle export, storage cleanup scan+run, storage location options, read-only download-queue stats, emulator health/repair plan, and `_plugin_version`.
- `tianyi_service.py` drops from 13,866 to 13,226 lines (−640); the base list gains `DiagnosticsFlowMixin` while the `main.py` / `tianyi_http.py` RPC/HTTP contract stays unchanged.
- `_redact_text` / `_runtime_arch_name` / `_tail_text` / `_task_to_view` / `_write_private_file` moved to `service_common.py` with re-exports left in `tianyi_service`; the two module-level patch targets in `tests/test_diagnostics.py` moved to `diagnostics_flow`.
- New `tests/test_diagnostics_flow_mixin.py` (6 contract tests: MRO, method reachability, helper ownership, patch targets, no duplicate methods, no reverse import/line budget).
- 2853 → 2859 tests (Linux CI).

## v0.39.0

### P0 refactor, phase 1: extract the Community domain

- New `community_flow.py` (`CommunityFlowMixin`, 20 methods / 442 lines): community API base / device-ID context and nickname/author normalization, same-shape server/local payload normalization (fixed comment field shape), remote-first community/comment/reaction/report/delete with local fallback, plus local offline-queue flush, pending counts and synced markers.
- `tianyi_service.py` drops from 14,340 to 13,866 lines (net −474); `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin, CommunityFlowMixin)` with the public RPC/HTTP contract unchanged.
- `COMMUNITY_BANNED_MESSAGE` now lives in the new module and is re-exported from `tianyi_service` (the `main.py` import surface is unchanged); `_is_within_dir` moved down into `service_common.py` and is imported from there by both the main module and the new mixin; one monkeypatch target in `tests/test_shared_profiles.py` moved to `community_flow`.
- New `tests/test_community_flow_mixin.py` (9 contract tests: MRO, 20 reachable methods, constant location, no reverse import, line budget, no duplicated definitions in the main file) and `tests/test_service_contract.py` (48 service/RPC contract snapshots: mixin inheritance, import surface, key methods of each business domain, RPC mappings, module boundaries).
- 2744 → 2853 tests (Linux CI).

## v0.38.0

### P0 refactor, phase 1B: extract the Mods domain

- New mixin modules: `mods_flow.py` (`ModsFlowMixin`, 57 methods), `mod_install_flow.py` (`ModInstallFlowMixin`, 24 methods), and `mod_profile_flow.py` (`ModProfileFlowMixin`, 10 methods) — 91 methods / 2,732 lines moved out of `tianyi_service.py`.
- `tianyi_service.py` drops from 17,130 to 14,340 lines; `class TianyiService(UpdateFlowMixin, ModsFlowMixin, ModInstallFlowMixin, ModProfileFlowMixin)` with the public RPC/HTTP contract unchanged.
- New `service_common.py` (`_safe_int` / `_launch_external`); `MOD_*` constants moved to the modules that use them, and 11 test monkeypatch targets were updated.
- New `tests/test_mods_flow_mixin.py` (6 contract tests: MRO, key methods, constant locations, no reverse import, line budget, no duplicate methods).
- 2738 → 2744 tests (Linux CI).

## v0.37.1

### Native task center enhancements

- **Task views**: `_task_to_view()` now also exposes `file_size/created_at/group_id/group_total/provider`; `task_center.build_task_view()` adds `size_bytes/downloaded_bytes/eta_seconds/group_total/group_id`, and `actions` gains `fallback_retry` and `diagnose`.
- **Tasks tab**: active rows show downloaded/total size, ETA and a volume badge; failed rows support "Retry Another Source" and "Diagnose" (stage/reason/suggestions modal); recent rows can be removed; bulk pause is disabled unless something is actually pausable; the 1.5 s poll is skipped while the document is hidden.
- Reuses the existing `retry_tianyi_task_with_fallback` / `diagnose_tianyi_task` callables (no new RPC); removal still deletes only the task record and keeps downloaded files.
- 30 new tests (6 task-center + 24 release-precheck); 2738 plugin tests (Linux CI).

## v0.37.0

### Native task center + configurable log path

- **Native task center**: the native game library gains a "Tasks" tab with In Progress / Failed / Recently Completed groups showing phase, progress percentage, speed, file name, update time and install state; it polls every 1.5 s only while the Tasks tab is open and stops when switching away.
- **Task actions**: per-task pause / resume / retry / remove (removal only deletes the task record, never downloaded files) plus bulk "Pause All / Resume All / Retry All", with retry returning a success/failure summary.
- **Callable**: new `get_tianyi_task_center` (`recent_limit` 1–100, default 20) aggregates counts and grouped lists; the aggregation lives in the side-effect-free, JSON-safe `task_center.py`.
- **Configurable log path**: `FREEDECKCY_LOG_FILE` overrides the log path with `~` expansion; only absolute paths whose parent directory already exists are accepted (no directories are created), and invalid/unusable values fall back to the default `/tmp/freedeckcy.log` (the system temp directory on Windows when `/tmp` is unavailable).
- `scripts/doctor.sh` / `make doctor` use the same variable: the actual log path is shown and checked for size/recent errors.
- 159 new tests; 2708 plugin tests (Linux CI).

## v0.36.0

### Mod Profile export/import

- Game detail Mod Profiles gains export: current active profile or enabled set → JSON file (default Downloads/custom path), 0600 atomic write, sha256.
- Import: pick JSON → inspect summary (profile/game/mod count/time/warnings) → match plan (matched/missing/version_mismatch/unknown) → apply matched entries (toggle + priority); version mismatches are not auto-applied.
- Export is redacted: no absolute paths/device_id/tokens/env; ≤1MB/≤500 mods.
- 2549 plugin tests passed.

## v0.35.0

### Install mods from URLs (Thunderstore / direct)

- Game detail Mods gains "Install from URL": Thunderstore page/version/download URLs and https direct zip links.
- Safety: https only; localhost/private IP literals/userinfo/non-443 ports/path traversal rejected; per-redirect validation; 2GB/300s limits; streamed temp file + sha256.
- Downloaded archives reuse the existing extract/metadata/archive/install path; metadata sidecar records source (kind/url/page_url/namespace/name/version/community/sha256/downloaded_at); list merges source.
- Dependencies are warnings only; the UI confirms third-party code risk.
- No site search/scraping; only user-provided links.
- 2399 plugin tests passed.

## v0.34.0

### Mod loader lifecycle

- Uninstall a loader (mods preserved by default) and a destructive "uninstall and delete mods" confirmation.
- Loader install-backup listing/restore with confirmation and rollback on failure.
- Native mod scanning/enable/disable for BepInEx/MelonLoader/SMAPI; explicit unsupported state for SKSE/ReShade.
- Open the native mod directory, clearly separated from the plugin's mod-manager directory.
- 2017 plugin tests passed.

## v0.33.0

### Full local mod lifecycle

- **Archives**: zip/tar/tgz/7z/rar; bundled 7zz/system 7z; path traversal/symlink/size limits rejected.
- **Loaders**: detect BepInEx/MelonLoader/SMAPI/SKSE/ReShade (Unity/Mono/IL2CPP/title heuristics), install from user-provided local folders/archives, backup overwritten files and roll back on failure.
- **Metadata**: SMAPI/Thunderstore/BepInEx/MelonLoader/ReShade manifests/READMEs for name/version/author/dependencies; metadata sidecars and install result display.
- **Dependencies & order**: missing/mismatched versions/cycles/topological order; warnings do not block install.
- **Game updates**: Steam appmanifest buildid/last_updated baseline; warns mods may be stale after a game update without auto-reinstalling.
- **Open folder**, metadata in list, loader/dependency/update UI cards.
- QA fixes: update detection prefers the real catalog Steam AppID and scans Steam libraries explicitly; tar/zip/7z entry limits and 7z timeout; flat archives fall back to the archive stem; legacy mods without metadata sidecars are lazily backfilled; 7z extraction internally re-inspects and cleans escaped siblings; uninstall removes the sidecar; `__MACOSX`/`.DS_Store` filtering.
- 1913 plugin tests passed.

## v0.32.0

### Local mod manager (P0)

- Game detail gains Mods: import local zip/folders, install/uninstall, enable/disable, priority/overwrite order, conflict hints and one-click restore vanilla.
- Original files are backed up before overwrite; disabling/uninstalling recomputes the enabled set and restores/switches the winning file; game updates that change targets are marked as conflicts and never overwritten silently.
- Per-game Mod Profiles: save current enabled set, apply and delete; default "Config N".
- Mods live in a dedicated directory rather than being scattered into the game folder; 5000 files/2GB limits, path traversal/symlink rejection; executable-code and backup warnings.
- 7z/rar are not supported yet; users are asked to use zip/folder.
- 1393 plugin tests passed.

## v0.31.0

### Local import / save vault / backup migration / environment health / playtime stats / profile ratings

- **Local game import**: scan download/install folders, detect platform/emulator/title, match catalog and dedupe; import scan results (ROM records/shortcuts; archives marked planned).
- **Save Vault snapshots**: game detail lists/creates/deletes snapshots and shows a read-only restore plan; local metadata index, no save file copies.
- **Backup & migration**: export a state backup, inspect it, and build a read-only restore plan from Settings; no automatic restore.
- **Emulator environment health**: per-platform install/version/BIOS/firmware/keys checks with read-only repair suggestions.
- **Playtime stats**: week/month/all totals, top 5, platform distribution and recent games.
- **Read-only download queue panel**: stats and first tasks; the existing download execution path is unchanged.
- **Shared profile ratings**: cards/preview show average, count, my rating, compatibility tags and tested version; 1–5 star rating.
- Web 1.13.0: rating API, popular sorting, compatibility tags, public discovery/rating on Web.
- 1256 plugin tests, 78 Web tests passed.

## v0.30.0

### Shared game launch profiles (community profiles)

- The Launch Profile section gains Share to Community: only fields the user explicitly selects are uploaded; environment variables are opt-in per key and default off; submissions go to admin review.
- New Community Profiles list per game (author/platform/updated/downloads/notes/summary) with preview, apply and report.
- Read-only preview before applying; environment variables are not applied unless selected in the preview; a Steam restart hint is shown after applying on PC.
- Server (Web 1.10.0) is review-before-publish and rejects dangerous env keys (PATH/LD_*/STEAM_COMPAT_*/XDG_* etc.); the plugin filters again.
- 38 new tests; 762 plugin tests, 62 Web tests passed.

## v0.29.0

### Game launch profile center (per-game profile)

- New per-game launch profile: launch arguments, Proton tool, emulator extra arguments, environment variables and notes; stored per `game_id` in `game_profiles.json` (0700/0600, atomic writes, 5000-entry cap).
- Installed PC games: applies Steam shortcut LaunchOptions (`freedeckcy:tianyi:<token>` + args) and a per-game Proton mapping; prompts for a Steam restart.
- Installed emulator games: rewrites `launch-freedeckcy.sh` with extra args and environment variables; 3DS CIA titles get an explicit unsupported message.
- Not-installed games: saved now and applied automatically during install/shortcut recovery.
- Detail page gains a Launch Profile section with load/save/reset and applied/restart-required status.
- 39 new tests; 724 plugin tests passed.

## v0.28.20

### Community moderation / review enhancements / offline queue

- Web 1.7.0: comment likes and "Hot" sorting, reports, device bans, and an admin community panel (stats/search/delete/ban/resolve reports).
- Plugin detail page: Latest/Hot sorting, comment likes, report, pending-sync badges, read-only when banned; Settings gains a community nickname.
- Offline queue: when the server is unreachable, reviews/reactions are stored locally and queued, then replayed automatically; 403 bans never write locally.
- Review author uses the community nickname; empty shows "Anonymous".
- 41 new plugin tests + 8 Web moderation tests; 685 plugin tests, 34 Web tests passed.

## v0.28.19

### Favorites / recent / hidden + batch install + shared reviews

- **My**: the library gains a "My" tab with Favorites / Recent / Hidden shelves; details can favorite or hide a game. Hidden games are excluded from the main catalog but remain under My → Hidden; Recent is ordered by local launch/install time. Preferences live in `<state>/library_prefs.json` (0700/0600, atomic writes).
- **Batch install**: the catalog page gains "Batch"; select up to 20 games and submit once. The backend creates install plans/download tasks in order, continuing when one fails and returning a success/failure summary.
- **Shared reviews/likes**: Web system 1.5.0 adds `/api/community/*` (anonymous device_id, reviews/likes, rate limits, admin deletion). The plugin prefers the server and shows "Shared"; on 404/network failure it falls back to local storage and shows "Local/Offline". Behavior is unchanged from v0.28.18 until the Web system is upgraded.
- 37 new tests (preferences/batch/community client/hidden filtering); 644 tests passed.

## v0.28.18

### Game detail reviews / likes / dislikes

- Every game detail page gains a "Player Reviews" section: like, dislike, review list and posting reviews (up to 500 characters).
- Likes/dislikes are a single toggleable reaction: clicking the active one clears it; counts update immediately.
- Reviews are stored locally in `~/.local/share/freedeckCY/community.json` (directory 0700, file 0600, atomic write); up to 200 reviews per game, and only local reviews can be deleted. There is no shared community backend yet, and the detail page says "stored on this device".
- 8 new regression tests (reaction switching/counts, add/delete, length/empty validation, persistence permissions, corrupt-file fallback); 607 tests passed.

## v0.28.17

### P0: update / cleanup / reinstall loop

- **One-click plugin update**: new callable `prepare_tianyi_update_install` returns the arch-matching update URL / SHA256 / version; Settings → Diagnostics gains an "Install Update" button that calls Decky's native installer (`utilities/install_plugin`), then downloads, verifies, overwrites and reloads the plugin after Decky confirmation. Falls back to "Download update" when Decky cannot auto-install.
- **Storage cleanup center**: new `storage_cleanup.py` + a Settings "Cleanup" tab; scans update packages, `*.freedeckcy-*` quarantined bad/partial files and legacy cloud-save backups, with per-category counts/sizes; only safe categories (updates, quarantine) are deleted, legacy backups are kept by default.
- **Reinstall from health/verify**: installed-card verification turns the button into "Re-download" when `needs_reinstall`; the health center gains a "Re-download (N)" batch action that re-creates download tasks in the original install parent (up to 20, one failure does not stop the rest) and refreshes the installed list.
- 12 new regression tests (update preparation / storage cleanup / batch reinstall); 599 tests passed.

## v0.28.16

### Batch retry failed tasks

- New callable `retry_all_tianyi_tasks` → `retry_all_failed_tasks()`: retries every `status=error` / `install_status=failed|gave_up` task in list order (up to 50); one failure does not stop the rest, returning `{attempted, succeeded, failed, results, errors}`.
- The QAM download list gains a "Retry All" button: recover failed tasks with one click after a network outage; a toast summarizes success/failure and the panel refreshes.
- Each task still goes through the normal retry path (complete files go straight to reinstall; automatic source fallback once); active/completed tasks are never batch-retried.
- 2 new regression tests cover ordering, continuing after one error, the no-op case and the auto-fallback flag; 587 tests passed.

## v0.28.15

### Range resume probe

- New `probe_resume_support()`: sends `Range: bytes=0-0` to the direct URL and decides resume support from headers only (206 / `Content-Range` / `Accept-Ranges: bytes` supported; 200 without range headers unsupported; errors, other statuses and invalid URLs conservatively assume supported).
- Recovery/rechain paths probe once when partial data exists: supported keeps progress via `changeUri`; unsupported logs `resume unsupported`, quarantines the partial file and restarts from zero instead of stalling on invalid retries.
- Normal downloads issue no extra request; results are logged for line troubleshooting.
- 10 new tests cover the four probe outcomes, error fallback, header merging, and both recovery branches; 585 tests passed.

## v0.28.14

### Install reliability

- **Installed-game verify/repair**: checks the install folder, main executable/ROM and Steam shortcut item by item; one click rebuilds the shortcut, Proton mapping and four-piece artwork; missing files are reported as requiring a reinstall instead of a fake success.
- **Full health check**: scans every installed game and summarizes OK / needs repair / needs reinstall in the library top bar, with one click to repair every repairable item (reinstall-required ones excluded).
- **Failure diagnostics**: failed tasks expose stage (resolve/download/extract/install), reason, suggestions, and whether retry/fallback is possible.
- **Source fallback**: retry a failed task on the other Tianyi/Baidu source for the same game; retrying on the current source falls back automatically once when the direct link cannot be re-fetched.
- **Pre-install environment preflight**: checks download/install folder writability and free space (512MB floor), available on the new Settings "Environment" tab; the install confirmation shows failed checks and changes the button to "Download Anyway".
- Non-Steam games without a logo fall back to portrait/landscape artwork.
- 20 new reliability tests; 574 tests passed.

### UI

- Language selector buttons flex to the panel width and align with the Game Library button.
- Removed temporary i18n diagnostic DOM attributes.

## v0.28.6

- i18n observer diagnostics and mount retry for the real UI document.
- 555 tests passed.

## v0.28.5

- Cross-realm `root.nodeType` scan fix so QAM text nodes are translated.

## v0.28.4

- Cross-document TreeWalker/MutationObserver/timer use `ownerDocument` + `defaultView`.

## v0.28.3

- i18n observer starts from the mounted root ref instead of module load.

## v0.28.2

- Full 434-entry dictionary: 235 direct Chinese strings + 199 `\uXXXX`-escaped strings.

## v0.28.1

- Fixed English not applying: escaped Chinese strings were missing from the dictionary.

## v0.28.0

- First-launch language selection: 中文 / English.
- Language persisted in `localStorage["freedeckcy.language"]`.
- QAM/settings/native library/detail translation layer; switchable from QAM home.

## v0.27.20

- Leftmost card focus ring fully visible; shelf scroll-snap/anchor fixes.
- 555 tests passed.

For v0.27.0 and earlier, see the Chinese [CHANGELOG.md](CHANGELOG.md).
