> English | [中文](README.md)

# FreedeckCY

[![CI](https://github.com/hulong1989/freedeckCY/actions/workflows/ci.yml/badge.svg)](https://github.com/hulong1989/freedeckCY/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/hulong1989/freedeckCY)](https://github.com/hulong1989/freedeckCY/releases)
[![License](https://img.shields.io/github/license/hulong1989/freedeckCY)](LICENSE)

> **About this project**: FreedeckCY is a derivative fork of [Freedeck](https://github.com/panyiwei-home/Freedeck);
> its version numbers start at **0.1.0** and are currently at **0.58.38**, which is not continuous with the original repository's 0.2–0.3 versions; the upstream author has stopped maintaining the project.
> Differences from upstream (already aligned / stronger here / not adopted) are documented in [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) §13.
>
> Community: see Issues / Discussions

FreedeckCY is a game-library downloader for **Steam Deck and Windows**: start from a community-maintained catalog, then browse → download from Tianyi / Baidu / Quark / Xunlei Drive → extract and install → add to the Steam library, with emulators, BIOS/firmware, save vault and cloud saves, game updates, community ratings and auto-updates.

This repository is the **Decky Loader plugin**. The Windows client and the Web catalog/cloud-save service share the same protocol.

> **Brand note (v0.58.27)**: the user-visible name is now **FreedeckCY**; technical identifiers (repo name/URL, env vars, data dirs, cloud-save root, UA, routes, zip top-level dir and release asset names) remain `freedeckCY`. The plugin directory stays `freedeckCY/`, while `plugin.json` `name` is `FreedeckCY`; see [CHANGELOG.en.md](CHANGELOG.en.md) v0.58.27 for the ≤v0.58.26 upgrade note.

## Latest Platform Compatibility (v0.58.38)
- **Windows 0.12.43 released (2026-12-30)**: fixes Baidu scan-confirm sticking on “scanned, confirm on phone” then expiring — helper continuous polling, 20s long-poll, `status=1+v` confirm, shared poll cookies, pan Referer; rebuilt helper `003aae84…`. portable 124,362,982 B / Setup 91,032,808 B, GitHub Release `win-v0.12.43`.
- **Windows 0.12.42 released (2026-12-28)**: syncs the no-`xml.etree` QR fix — helper no longer imports SVG at module load, Quark/Xunlei prefer PNG and do not fail when SVG fails; rebuilt helper `fb1c230f…`. portable 124,361,750 B / Setup 91,046,112 B, GitHub Release `win-v0.12.42`.
- **Windows 0.12.41 released (2026-12-28)**: fixes the 0.12.40 real-device login regressions — Baidu QR content (real qr_content/PNG), Baidu/Quark post-scan verification/auto-health false failures, Baidu 405 rate-limit cooldown, Quark/Xunlei PNG fallback; rebuilt helper `87c3fc8a…`. portable 124,359,645 B / Setup 91,110,880 B, GitHub Release `win-v0.12.41`.
- **Windows 0.12.40 released (2026-12-27)**: all four cloud-drive logins reworked — Tianyi official PC appId 9317140619 full flow + ssoLogin cookie; **new Baidu QR login** (stokenList drive STOKEN + verification); Quark 302/capability; Xunlei keeps the real-scan-verified old client + v3 wrapper; rebuilt helper (`645a40a1…`, includes `baidu_qr`). portable 124,343,909 B / Setup 91,058,920 B, GitHub Release `win-v0.12.40`.
- **Windows 0.12.39 released (2026-12-27)**: game catalog now syncs plugin Discover/auto-shuffle (every 15s) via Web 1.85.6 `/api/catalog/search?sort=discover&seed=`; portable ZIP 124,274,887 B / Setup 90,984,088 B, GitHub Release `win-v0.12.39`.
- **Windows 0.12.38 released (2026-12-26)**: cloud-drive QR login/download fixes + rebuilt cloud-helper (`f5302429…`, fixes the Tianyi QR recursion P0); portable ZIP 124,274,313 B / Setup 90,960,432 B, Web manifest `win-client/latest` = 0.12.38, GitHub Release `win-v0.12.38`; new self-signed certificate (SHA1 `3FC74293A70316E1D7A603105D063C89F241A148`), auto-update works from 0.12.37+. Clients ≤0.12.36 still only trust the old certificate and must manually download 0.12.37 or later.


- **v0.58.38 four-drive login fixes**: Tianyi moved to official PC appId 9317140619 full flow (unifyLoginForPC→getUUID→qrcodeLoginState→getSessionForPC→ssoLogin cookie) + native QAM QR; Baidu stokenList drive STOKEN + post-login verification; Quark 302 cookie rotation/capability check; Xunlei keeps the real-scan-verified old client + v3 wrapper with transient handling; all four run auto health checks after login.
- **v0.58.34 library auto-shuffle**: the default Discover view rotates every 15s (no manual Shuffle click), changing hero/category shelves/recently-updated shelf; it pauses during search/filter/batch/install/detail/page 2+/scrolled down/hidden tab; the search row shows an "Auto-shuffle every 15s" hint.
- **v0.58.33 library Discover shuffle**: default sort is now Discover with a random seed per open; new Shuffle button, refresh/clear/reopen reshuffle; the recently-updated shelf rotates 12 of up to 50 additions by the same seed; load-more stays duplicate-free per seed; explicit default/name/size sorts remain deterministic.
- **v0.58.32 cloud-drive QR login + download fixes**: Quark QR now flushes `auth/pc/flush` and requires `__puus` (no false success); Baidu `qrbdusslogin` non-strict JSON parsing, bdstoken `/disk/main` fallback, pan-domain cookie/auth-hop STOKEN; Tianyi/Quark folder shares recursively expanded (194 PS3 entries, Sakura Wars 10 parts); Baidu QR image disappearing after the first poll, Tianyi bridge visibility killing the QR, Quark/Xunlei poll state machine; Xunlei refresh_token + post-login transfer download links; automatic direct-link relink with refreshed Cookie/headers, stale package quarantine, relative subpaths; plan RPC redaction; Windows helper Tianyi QR recursion P0 (see Windows CHANGELOG).
- **v0.58.31 audit backlog fixes**: changing the "backup path" now immediately invalidates the old restore plan / inspect result / errors and disables execution until a new plan is generated; every Mod-area loader (list / loader / dependencies / game update / backups / native mods / configs) shares a sequence + mounted + game + installed guard so stale responses never overwrite after switching games, uninstalling, reinstalling or unmounting; the Mod config editor gets an always-visible top Close button and Escape fallback, and the other market / config modals share `useFdcModalEscape` (ownerDocument + input guard + stacking + cleanup + busy protection); Steam Workshop local timeout / fallback / status text is translated in English while backend dynamic Chinese errors stay verbatim; synced the new `missing_pwd` health status from Web 1.85.2 (pending deployment) ("Missing passcode", red risk source skipped by auto-pick).
- **v0.58.30 audit fixes**: English backup-restore confirmation no longer mixes Chinese fragments; Steam Workshop result rows show Mod titles; stale list/detail request races fixed; footer action descriptions (Esc Close, etc.) are translated correctly in English.
- **Steam Workshop modal dismiss fix (v0.58.30)**: the `SteamWorkshopModal` root Focusable now has `onCancel` (B/Back closes); an always-visible Close button was added at the end of the header row; a window `keydown` Escape fallback is included (ignored inside inputs); other standalone market / config modal roots also get `onCancel`.
- **Device-verified fixes (v0.58.28)**: the detail eyebrow is no longer forced to uppercase (brand casing restored); `translateString()` is now language-gated so Chinese-mode confirmation modals stay Chinese (English mode unchanged); uninstalled games no longer request Mod list/config data or show red load errors — friendly hints only.
- **Display brand (v0.58.27)**: user-visible text now uses `FreedeckCY`; `plugin.json` `name`, the frontend `manifest.name`, the `name` returned by `definePlugin`, and the self-update `utilities/install_plugin` argument are `FreedeckCY`; `plugin_directory` and the settings/data directories remain `freedeckCY` (unaffected). **Upgrading from ≤v0.58.26**: the old built-in updater still calls the Decky installer with the old name; if the update stops, restart Decky Loader or reinstall the v0.58.27 zip via "Developer → Install plugin from file" and restart Decky Loader once. From v0.58.27 on, self-update uses the new name.
- **SteamOS 3.9.8 + Decky Loader 4.0.0**: frontend dependencies upgraded to `@decky/ui 5.0.4` / `@decky/api 1.2.0` for the new ESModule Steam client; the loader API still connects with v2 and remains compatible with Decky 3.3.1 and 4.0.0. 18 `DFL.*` exports/nested members were statically audited, with safe fallbacks when `staticClasses` / `gamepadTabbedPageClasses` are missing or empty; not yet verified on a physical Deck.
- **Python 3.14**: Decky 4.0.0 bundles Python 3.14.8; this round passes **4789 passed / 10 skipped** on Python 3.12.14 (v0.58.30 previously passed 4768 passed / 10 skipped on both 3.14.11 and 3.12.14; Python 3.14 is not installed in this environment, so it was not re-run); CI runs a 3.12 + 3.14 matrix.
- **Decky Plugin Store**: metadata, license, layout and checker adaptations are in place, but the plugin is **not submitted and not approved**; content-policy, AI/LLM and store-build runtime blockers remain. See [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md) before submitting a PR.

## Overview

- **Two clients, one library**: Steam Deck Decky plugin + Windows desktop client, sharing the catalog and cloud-save account.
- **Four cloud providers**: Tianyi, Baidu, Quark and Xunlei Drive, with share resolving, transfer/direct links and source fallback.
- **Mod market**: Thunderstore community auto-match, search/details/versions and one-click install; local mod loader/dependencies/uninstall.
- **QR sign-in**: native Quark / Xunlei QR login in QAM, saving Cookie/Authorization automatically; Tianyi QR and Baidu web login.
- **Install pipeline**: aria2 multi-connection download, 7zz extraction, Steam shortcuts, Proton mapping and split archives.
- **Emulators & firmware**: 10 platforms (FC/GBA/MD/NDS/3DS/PS1/PS2/PSP/PS3/Switch), BIOS/firmware setup and first-run configuration.
- **Saves & community**: Save Vault snapshots, per-game cloud saves, cross-device sync, ratings/comments and shared launch profiles.
- **Maintenance**: signed catalogs, game update detection, auto-update, diagnostics and backups.

> Web: https://your-freedeckcy-server.example (catalog, submissions, accounts, cloud saves, community, covers and update delivery)
> Current versions: plugin **0.58.38** / Windows **0.12.43** / Web **1.85.6**

> ⚠️ **Disclaimer**
> This project collects game resource share links from the Internet; it constitutes **distribution of pirated resources**, violates cloud-drive terms of service, and involves copyright risk. The engineering work in this repository only covers dependencies, packaging, bug fixes, documentation and tests, and does **not recommend or endorse** deploying or using it on actual devices. Please support genuine copies.

---

## Screenshots

| QAM plugin home | Native game library | Game details |
|:---:|:---:|:---:|
| <img src="docs/images/qam-home-en.png" width="280" alt="QAM plugin home"> | <img src="docs/images/game-library-en.png" width="280" alt="Native game library"> | <img src="docs/images/game-detail-en.png" width="280" alt="Game details"> |
| Bilingual language switch, Game Library / Settings entries | Search, filters, category shelves and installed tab | Details, download-source choice and install actions |

## Current Status

| | Description |
|---|---|
| Current version | **0.58.38** (see [CHANGELOG.md](CHANGELOG.md) / [English summary](CHANGELOG.en.md)) |
| Code baseline | Forked from upstream Freedeck's early version (0.2) dated 2026-02; upstream is no longer maintained |
| Tests | **4789 tests (Linux CI)**, covering offline logic for catalog, installation, cloud saves, Baidu, emulators, storage, updates and more |
| CI | Python tests / UI build / frontend hooks scope check / x86_64 and aarch64 runtime smoke tests |
| Data directory | `~/.local/share/freedeckCY/` (`state.json` permissions 0600, directory 0700) |
| Game catalog data | **CSV is no longer synced to this repository**; clients/plugin fetch the Web catalog on first run (about 12k live entries, continuously updated) |
| Web system | A separate project, not in this repository and not included in the plugin package; currently **Web 1.85.6** (game catalog, four cloud providers, accounts and cloud saves, community comments, cover proxy, plugin/Windows update delivery); the plugin only pulls and verifies the server CSV via `catalog_url` |

### Documentation Index

| Document | Contents |
|---|---|
| [docs/WINDOWS_CLIENT.md](docs/WINDOWS_CLIENT.md) | Windows client overview, features, architecture and data paths |
| [docs/WEB_SYSTEM.md](docs/WEB_SYSTEM.md) | Web system overview, catalog/accounts/cloud saves/update delivery and deployment |
| [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) | Implementation structure, native game library/input model, protocols, data and boundaries |
| [docs/DEVELOPMENT.en.md](docs/DEVELOPMENT.en.md) | Local development, on-device CEF debugging, testing, troubleshooting, submission checklist |
| [docs/DROIDDECK.en.md](docs/DROIDDECK.en.md) | Android/ARM64 installation, feature support, input and troubleshooting |
| [docs/ROADMAP.en.md](docs/ROADMAP.en.md) | Future directions and what has landed |
| [docs/UPSTREAM_SERVER.en.md](docs/UPSTREAM_SERVER.en.md) | Analysis of upstream server dependencies (FreedeckCY does not depend on it) |
| [CHANGELOG.md](CHANGELOG.md) | Per-version change log |

## Core Features

### Game Library and Downloads

- **Decky native game library**: browse, search, platform/category filtering, sorting, pagination, load more, an installed page, **My** (favorites/recent/hidden) and **batch install** inside the plugin, with no web page required.
- **Three-stage visual overhaul of the game library**: responsive cover grid, Hero recommendation area, card source/installed badges, collapsible filter toolbar, category shelves, poster-style detail page, installed cards, skeleton screens and focus animations.
- **Bilingual UI**: choose Chinese / English on first launch, and the choice is stored locally; it can be switched at any time from the QAM home page or Settings, and QAM, settings, library, details, common dynamic states, and update-check toasts go through the English translation layer; Steam-owned/backend dynamic messages may still appear in Chinese.
- **Steam Deck native input**: D-pad/left-stick focus navigation, A to select, B to close details/library, L1/R1 to switch pages, L2/R2 to scroll about 0.8 screen; touchpad/touch scrolling for vertical lists and horizontal shelves; the focused card automatically scrolls into view, with the focus ring/top safe area fully visible.
- **Detail-page reviews**: every game detail page supports like/dislike, posting/deleting reviews, review likes and reports, with Latest/Hot sorting; when Web 1.7.0 is available it uses shared reviews (nickname, bans, admin moderation), otherwise it falls back locally and queues changes for replay.
- **Launch profile center**: per-game launch arguments, Proton tool, emulator extra arguments, environment variables and notes; PC games get Steam LaunchOptions + per-game Proton mapping, emulator games get a rewritten launcher script, and not-installed games apply the profile after install.
- **Profile sharing**: submit a local launch profile to the community (environment variables opt-in and default off), reviewed by admins before publication; other users can browse by game, preview and apply with one click, and report unsuitable profiles.
- **Local import / Save Vault / backup migration**: scan local games, snapshot saves with a read-only restore plan, and export a state backup with a migration plan.
- **Environment health / playtime stats / profile ratings**: emulator environment checks, weekly/monthly playtime, and shared-profile ratings with compatibility tags.
- **Local mod manager**: import local zip/tar/7z/rar/folders with install/uninstall, enable/disable, priority conflicts, backup/restore vanilla and per-game Mod Profile export/import; loader detect/install/uninstall/backup restore, native mod enable/disable, metadata/dependencies/load order, game-update detection, mod config file editing and auto update check on open; install from Thunderstore/GameBanana/Nexus download URLs (no in-app search).
- **Single/dual cloud-drive resources**:
  - A single Tianyi entry or a single Baidu entry can both go directly into the catalog.
  - When the same game exists on both Tianyi and Baidu, the entries are merged automatically, and the detail page lets the user choose "Tianyi Cloud Drive / Baidu Netdisk".
  - Cards show the source: `size · Tianyi Cloud Drive / Baidu Netdisk`.
- **Download and install pipeline**: aria2 multi-connection download (16 segments by default) → 7zz extraction → automatically write the Steam shortcut, Proton compatibility mapping and cover art.
- **Multi-volume/multi-part archives**: recognizes common multi-volume schemes such as `.7z.001` / `.part1.rar` / `.z01+zip`; installs only after all parts are downloaded, extracts only the main volume, and registers the Steam shortcut only once.
- **Resume and recovery**: aria2 runtime metadata is persisted; the plugin reattaches to the existing process on reload, and when the session is lost it claims tasks by file path and refreshes the original direct link to resume. Before resuming it probes Range support; on routes without resume support it quarantines the partial file and restarts from zero.
- **Integrity protection**: compares on-disk results against catalog sizes; anomalies are quarantined first and re-downloaded for self-healing. `7z t` validation (best-effort) before extraction; corrupted archives are automatically re-downloaded once.
- **Extraction protection**: waits for `.aria2` files to be released and sizes to stabilize before extracting; empty files/HTML error pages are intercepted early.
- **Steam config safety**: timestamped backups (12 kept) are made before writing `shortcuts.vdf` / `config.vdf`; files are not rewritten when unchanged.
- **Download management**: pause/resume all, global speed limit, retry failed tasks individually or all at once; task progress is shown on the plugin home page.
- **Native task center**: the native game library gains a "Tasks" tab with In Progress / Failed / Recently Completed groups showing phase, progress and speed; per-task pause/resume/retry/remove (removal keeps downloaded files) and bulk Pause All/Resume All/Retry All; it polls every 1.5 s only while the Tasks tab is open.
- **Task center enhancements (v0.37.1)**: active rows show downloaded/total size, ETA and a volume badge; failed tasks support "Retry Another Source" and "Diagnose" (stage/reason/suggestions); recent tasks can be removed directly; polling is skipped while the document is hidden.
- **Install reliability**:
  - **Pre-install environment preflight**: checks that the download/install folders are writable and have free space; a manual check lives on the Settings "Environment" tab, and the install confirmation warns with "Download Anyway" when issues are found.
  - **Installed-game verify/repair**: checks the install folder, main executable/ROM and Steam shortcut item by item; one click rebuilds the shortcut, Proton mapping and four-piece artwork, and clearly reports when files are missing and a reinstall is required.
  - **Full health check**: the library top bar summarizes OK/issues/reinstall-required and lists abnormal games, with one-click repair for repairable items or "Re-download" for games that need a reinstall.
  - **Failure diagnostics/source fallback**: failed tasks expose stage, reason and suggestions; retry on the other Tianyi/Baidu source for the same game, and a failed retry on the current source falls back automatically once.
- **Storage locations**:
  - The download directory supports one-tap switching between "internal drive / SD card / external storage".
  - The internal drive is fixed to `~/Downloads`; external storage uses `<SD>/freedeckCY/downloads` and shows the free space.
  - The install directory likewise supports switching between "internal drive / SD card / external storage"; the internal install directory is fixed to `~/Games/freedeckCY`.
- **Optional launch file**: the catalog `executable_name` specifies the main PC exe / ROM; leave it empty for auto-detection.
- **Refresh without restart**: attempts SteamClient Refresh after installation, and prompts to restart Steam if that fails.

### Baidu Netdisk

- **QR-code login to Baidu Netdisk**: Passport `getqrcode → unicast → qrbdusslogin`, saving `BDUSS/STOKEN/PTOKEN` and the QR-login session cookies.
- **Login health check**: the settings page checks BDUSS, STOKEN, account info, bdstoken and the `/FreedeckTmp` transfer directory.
- **Share parsing**: `share/verify` obtains `BDCLND` → opens the `/s/1...` page → `share/list` paginated at 100 entries per page.
- **Transfer and download**: create `/FreedeckTmp` → `share/transfer` (`ondup=overwrite`) → `filemetas` → dlink 302, then clean up temporary files after installation.
- **Optional OpenAPI fallback**: when QR-login cookies are unavailable, a Baidu Open Platform app can be configured; the primary path is still web cookies.
- **Cookie storage**: `baidu_login` in `state.json`, file permissions 0600; cleared on logout.

### Catalog and Updates

- **Server CSV catalog**: "Check and update game list" on the settings page uses ETag / Last-Modified + SHA256 to decide; downloads only when there are changes and reports the number of new entries.
- **Ed25519 signatures**: both the catalog CSV and the update manifest are verified; if verification fails, the old catalog is kept.
- **Built-in catalog server**:
  - The default address is encoded into the build, and the real address is not shown on the settings page.
  - Leave the settings field empty → use the built-in server.
  - Enter a URL manually → overrides the built-in address; clear and save → restores the built-in one.
  - Catalog updates are checked automatically at startup.
- **Plugin updates via our own server**:
  - The catalog server is queried first (Web 1.3.0+):
    ```text
    GET /api/update/latest
    GET /api/update/latest.json.sig
    GET /api/update/asset/<file>.zip
    ```
  - The version manifest is Ed25519-verified, and the update package is SHA256-checked.
  - Falls back to GitHub Releases when the server is unavailable.
  - Clicking "Check for updates" manually forces a cache bypass; automatic checks are cached for 2 minutes.
  - Update packages are always saved to the internal drive at `~/Downloads` and no longer follow the SD-card download directory.
- **In-plugin update**: check via "Diagnostics → Plugin Update"; "Install Update" calls Decky's native installer and, after confirmation, downloads/verifies/overwrites/reloads automatically; you can still download the package and install manually.
- **Diagnostics and self-check**: checks plugin version, catalog, runtime, Steam, SD card, network, Baidu QR login, tasks and logs; one-tap export of a redacted zip.
- **Storage cleanup**: the Settings "Cleanup" tab scans update packages, quarantined bad/partial files and legacy cloud-save backups with per-category sizes; only safely re-downloadable files are removed.

### Cloud Saves, Emulators and Playtime

- **Automatic cloud saves**: Ludusavi manifest (53k+ games) + gamewatch process detection; after a game exits, only that game is uploaded, and unchanged saves are skipped automatically.
- **Cloud save restore**: conflict detection and in-place backup before overwriting; supports save restore for PC Proton and emulators.
- **10 emulator platforms**: GBA (mGBA) / PSP (PPSSPP) / NDS (melonDS) / PS1 (DuckStation) / FC, MD (Mesen2) / 3DS (Azahar) / PS2 (PCSX2) / PS3 (RPCS3) / Switch (Eden).
  - Official packages are downloaded online on first installation; emulators are not bundled in the plugin package.
  - 3DS/PS2/PS3 are x86_64 only; automatically hidden on aarch64.
  - BIOS/firmware deployment: PS1/PS2 BIOS, PS3 firmware, 3DS system files and Switch keys must be provided by the user.
- **PS1 multi-disc**: multiple `.cue/.chd` files automatically generate `freedeckcy-multidisc.m3u`.
- **Playtime**: accumulated by listening to Steam launch/exit events; displayed only on the detail pages of games managed by FreedeckCY.

### Engineering and Security

- **Frontend hooks scope check**: `scripts/check-ui-scope.mjs` checks for undefined identifiers in `useMemo/useCallback/useEffect` dependency arrays; run in CI and by `make check-ui` to prevent settings-page `ReferenceError`s from shipping again.
- **Update flow extracted**: `UpdateFlowMixin` in `py_modules/update_flow.py` handles server/GitHub update checks and downloads, while `TianyiService` only orchestrates.
- **P0 refactor, phase 1B (v0.38.0)**: the 91-method / 2,732-line Mods domain moved into three mixins — `mods_flow.py` / `mod_install_flow.py` / `mod_profile_flow.py` — plus `service_common.py`; the main file drops from 17,130 to 14,340 lines with the public RPC/HTTP contract unchanged. Diagnostics/storage, install, cloud-save, login, panel and covers will follow in later phases.
- **P0 refactor, phase 1D (v0.39.0)**: the 20-method / 442-line Community domain moved into `CommunityFlowMixin` in `community_flow.py`, and `COMMUNITY_BANNED_MESSAGE` moved with it and is re-exported by the main module; the main file drops from 14,340 to 13,866 lines with the public RPC/HTTP contract unchanged.
- **P0 refactor, phase 1C (v0.40.0)**: the 16-method / 617-line Diagnostics + Storage domain moved into `DiagnosticsFlowMixin` in `diagnostics_flow.py`; five helpers (`_redact_text` / `_tail_text` / `_task_to_view`, etc.) moved to `service_common.py`; the main file drops from 13,866 to 13,226 lines.
- **P0 refactor, phase 2A (v0.41.0)**: the 53-method / 2,038-line install/uninstall domain moved into `install_flow.py` + `install_post_flow.py`; `service_common.py` gains exception/share-URL/size/redaction helpers; the main file drops from 13,226 to 11,103 lines.
- **P0 refactor, phase 2B (v0.42.0)**: the 55-method / 2,726-line cloud-save domain moved into `cloud_save_flow.py` / `cloud_save_restore_flow.py` / `cloud_path_flow.py`; the main file drops from 11,103 to 8,347 lines.
- **P0 refactor, phase 3A (v0.43.0)**: the 29-method / 1,096-line login-capture domain moved into `LoginCaptureFlowMixin` in `login_capture_flow.py`; `LocalWebNotReadyError` moved to `service_common.py`; the main file drops from 8,347 to 7,232 lines.
- **P0 refactor, phases 3B/3C/3D (v0.44.0)**: 72 login/catalog/cover/panel methods / 2,099 lines moved into `login_flow.py` / `catalog_flow.py` / `cover_flow.py` / `panel_flow.py`; the main file drops from 7,232 to 5,027 lines; fixed the post-install scheduling test race.
- **P0 refactor, phases 4A/4B/4C (v0.45.0)**: 55 tasks/installed/playtime/library methods / 1,892 lines moved into `tasks_flow.py` / `installed_flow.py` / `playtime_flow.py` / `library_flow.py`; the main file drops from 5,027 to 3,123 lines.
- **P0 final phases 4D/4E/4F (v0.46.0)**: 60 local-import/profiles/Save-Vault methods / 2,256 lines moved into `local_import_flow.py` / `profiles_flow.py` / `save_vault_flow.py`; the main file drops from 3,123 to **1,004 lines**, reaching the P0 target of <1,500.
- **P0 complete**: 17,130 → 1,004 lines, every business domain is mixin-based.
- **P1.4 complete (v0.48.0)**: pure-Python cloud upload/share (`cloud_crypto.py` / `tianyi_cloud_upload.py` / `tianyi_share_resolver.py`) is the default; the default Release is **node-free** (~10.9 MB); `FREEDECKCY_CLOUD_IMPL=auto|python|node` can still switch, and local `make runtime` keeps Node for fallback/comparison.
- **Local HTTP service**: listens only on `127.0.0.1:59271`, validates Host/Origin, and caps the request body size.
- **Cookie/token redaction**: logs, diagnostic bundles and error messages redact BDUSS/STOKEN/cookies.
- **Bundled CA**: `py_modules/cacert.pem` takes precedence over system CAs, avoiding certificate errors caused by an incomplete Decky Python CA bundle.
- **Configurable log path**: `FREEDECKCY_LOG_FILE` overrides the default `/tmp/freedeckcy.log` with `~` expansion; only absolute paths whose parent directory already exists are accepted (no directories are created), and invalid/unusable values fall back to the default; logs remain 0600 + O_NOFOLLOW with 5 MB × 3 rotation; `make doctor` uses the same variable and shows the actual path.
- **CI**: pytest, ruff/mypy static checks, UI build, hooks scope check, x86_64/aarch64 runtime smoke tests, catalog data validation and packaging smoke tests; pushing a tag publishes a GitHub Release automatically.

## Requirements

- SteamOS or another Linux (x86_64 / aarch64)
- [Decky Loader](https://github.com/SteamDeckHomebrew/decky-loader)
- A Tianyi Cloud Drive account; the Baidu Netdisk feature requires a Baidu account for QR-code login
- External dependencies fetched by the plugin itself: `aria2c`, `7zz`; the default Release does **not** bundle Node (pure-Python cloud path), while local/fallback builds can still include it via `make runtime`

## Installation

### Option A: Release package (recommended)

Releases provide installation packages with bundled runtime binaries:

| Package | Applicable device |
|---|---|
| `freedeckCY-v0.58.1.zip` | Steam Deck / x86_64 Linux |
| `freedeckCY-v0.58.1-arm64.zip` | DroidDeck / Android ARM64 |

After downloading, use **Decky → Developer → Install plugin from file**, select the corresponding zip, and restart Decky Loader.
Checksums are available in the `.sha256` files attached to the Release.

### Option B: Build from source

```bash
git clone <this-repo> freedeckCY && cd freedeckCY
make runtime              # download aria2c / 7zz / node to defaults/runtime/
make runtime RUNTIME_ONLY=aria2,7z   # skip node (pure-Python cloud)
make package              # produces dist-artifacts/freedeckCY-v0.58.1.zip
```

### Option C: DroidDeck / ARM64

```bash
make runtime ARCH=aarch64
make package-droiddeck    # produces dist-artifacts/freedeckCY-v<version>-arm64.zip
```

Use **Import plugin zip** in DroidDeck's Decky menu. See [docs/DROIDDECK.en.md](docs/DROIDDECK.en.md) for details on paths, Proton and Android storage.

## First Use

1. Install the plugin and restart Decky Loader.
2. Decky quick access menu → FreedeckCY → Settings:
   - Paths → Download directory: choose "Internal drive" or SD card.
   - Paths → Install directory: choose internal or external.
   - Game catalog: the built-in server is used by default; no input is needed.
3. Account → QR-code login to Tianyi Cloud Drive / Baidu Netdisk (as needed).
4. Game Library → select a game → choose a download source (when both cloud drives are available) → install.
5. Settings → Diagnostics → run self-check / export diagnostic bundle.

## Developing from Source

### Python side

After changing `py_modules/`, simply reload the Decky plugin; no build is required.

### React plugin panel

```bash
pnpm install
pnpm build          # produces dist/index.js
pnpm check:ui       # hooks dependency scope check
```

### Tests and checks

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest -q          # or make test; currently 4789 cases
make check-ui                # frontend hooks scope check
make doctor                  # environment diagnostics (read-only)
make package-droiddeck       # ARM64 package
```

CI also runs catalog data validation, commit validation, packaging smoke tests and x86_64/aarch64 runtime smoke tests.

More details:

- [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) — architecture, sequences, interfaces, issue list
- [docs/DEVELOPMENT.en.md](docs/DEVELOPMENT.en.md) — development, debugging, troubleshooting
- [docs/DROIDDECK.en.md](docs/DROIDDECK.en.md) — Android / ARM64
- [docs/ROADMAP.en.md](docs/ROADMAP.en.md) — future plans
- [docs/UPSTREAM_SERVER.en.md](docs/UPSTREAM_SERVER.en.md) — reverse-engineering notes on the upstream server dependency

## Common Environment Variables

| Variable | Purpose |
|---|---|
| `FREEDECKCY_CATALOG_CSV_URL` | Overrides the built-in catalog server address (for headless/automated deployments) |
| `FREEDECKCY_GAME_CATALOG_CSV` | Overrides the resource catalog CSV path |
| `FREEDECKCY_COVER_INDEX_CSV` | Overrides the cover index CSV path |
| `FREEDECKCY_CATALOG_JSON` | Reads NewFreedeck-compatible JSON instead (local path or `https://`, disabled by default) |
| `FREEDECKCY_ARIA2_BIN` | Specifies the aria2c path |
| `FREEDECKCY_7Z_BIN` | Specifies the 7zz path |
| `FREEDECKCY_ALLOW_CATALOG_HTTP` | Set to `1` to enable catalog import/rollback HTTP endpoints (off by default; QAM uses RPC) |
| `FREEDECKCY_CLOUD_IMPL` | `auto` (default, Python first) / `python` (never Node) / `node` (legacy) |
| `FREEDECKCY_NODE_BIN` | Node path (fallback only) |
| `FREEDECKCY_PROTON_TOOL` | Overrides the Proton compatibility tool name; `none` means no mapping is written |
| `FREEDECKCY_STEAM_ROOT` | Overrides the Steam root directory (Flatpak / custom installs) |
| `FREEDECKCY_STATE_FILE` | Path to the state.json used by `clear_freedeckcy_tasks.sh` |
| `FREEDECKCY_LOG_FILE` | Overrides the log file path (default `/tmp/freedeckcy.log`; must be absolute with an existing parent directory, invalid/unusable values fall back to the default; set before the plugin starts) |
| `FREEDECKCY_PORT` | Local service port checked by `make doctor` (default 59271) |
| `FREEDECKCY_TLS_CA_FILE` | Overrides the TLS CA file (the bundled `cacert.pem` takes precedence by default) |
| `FREEDECKCY_LUDUSAVI_MANIFEST` | Overrides the Ludusavi save manifest path |
| `FREEDECKCY_BAIDU_OPENAPI_APP_KEY` | Baidu Open Platform App Key (optional fallback) |
| `FREEDECKCY_BAIDU_OPENAPI_SECRET_KEY` | Baidu Open Platform Secret Key (optional fallback) |
| `FREEDECKCY_BAIDU_OPENAPI_REFRESH_TOKEN` | Baidu refresh_token (headless environments) |

Emulator path variables (`FREEDECKCY_MGBA_BIN`, `FREEDECKCY_PPSSPP_BIN`, etc.) are described in [docs/DEVELOPMENT.en.md](docs/DEVELOPMENT.en.md).

## How It Works (One-Screen Overview)

```text
Catalog: built-in/custom CSV (Ed25519 signature verification)
        │
        ▼
Resolve share link (Tianyi / Baidu cookies) → direct link + cookies
        │
        ▼
aria2c multi-connection download ──▶ 7zz extraction ──▶ Steam shortcut/Proton/cover
        │
        ▼
Game appears in the Steam library (try refresh without restart; restart Steam on failure)

Plugin update: own server /api/update/latest (signed manifest)
        │
        ▼
Download package to ~/Downloads → SHA256 → Decky install from file
```

Cloud saves take a different route: `Proton prefix save directory → 7z + manifest.json → cloud drive freedeckCYCloudSaves/`; restoring reverses the steps and asks for conflict confirmation.

## Directory at a Glance

```text
main.py                     Decky plugin entry (thin RPC forwarding + background maintenance loop)
py_modules/
  tianyi_service.py         Business orchestration: install/cloud saves/login/playtime/diagnostics
  update_flow.py            Plugin update checks and downloads (UpdateFlowMixin)
  tianyi_client.py          Tianyi Cloud Drive protocol, TLS, direct links, upload
  baidu_client.py           Baidu web protocol: verify/list/transfer/direct link/cleanup/health check
  baidu_qr.py               Baidu Passport QR login (BDUSS/STOKEN/PTOKEN)
  catalog_signature.py      Ed25519 verification of catalog/update manifests
  game_catalog.py           Catalog parsing, platform/category, provider merge, cover index
  storage_options.py        Internal drive / SD / external storage detection
  tianyi_http.py            Local HTTP routing
  tianyi_store.py           state.json data model and read/write
  server_manager.py         aiohttp lifecycle, Host/Origin validation
  aria2_manager.py          aria2 runtime reuse, JSON-RPC, resume
  seven_zip_manager.py      7zz extraction/compression, `7z t` validation
  emulator_manager.py       Emulator registry and online download (10 platforms)
  emulator_setup.py         BIOS/firmware deployment, portable configuration
  save_manifest.py          Ludusavi save matching
  gamewatch.py              Game process detection (automatic cloud saves)
  steam_shortcuts.py        Steam shortcuts/Proton/cover art/backups
  archive_bundle.py         Multi-volume detection
  cacert.pem                Bundled CA bundle
src/index.tsx               Decky panel (build output in dist/)
scripts/check-ui-scope.mjs  Frontend hooks scope check
defaults/tianyi_catalog     Runtime catalog cache (CSV not committed; fetched from Web on first run)
defaults/ludusavi           Save manifest (53,549 games)
submissions/                Repository game submission JSON / schema
py_modules/node_fallback/*.js                Node fallback scripts (share resolver, cloud-save upload; Python is the default)
scripts/                    Runtime fetching/packaging/diagnostics/catalog validation/submission merging
docs/                       Architecture/development/roadmap/DroidDeck
tests/                      pytest cases (4789)
CHANGELOG.md                Version changes
Makefile                    runtime / package / package-droiddeck / test / check-ui / doctor / ...
```

## Security Notes

- The local service listens only on `127.0.0.1`, and Host must be a loopback address; write requests validate Origin and reject cross-site requests.
- It never returns `Access-Control-Allow-Origin: *`.
- `share_url` only accepts `cloud.189.cn` / `*.189.cn` / `pan.baidu.com`.
- `state.json` contains login cookies; directory 0700, file 0600.
- Update manifests are Ed25519-verified, and update packages are SHA256-checked.
- Cloud saves are backed up in place as `*.freedeckcy-bak-<timestamp>` before being overwritten.

## Standalone Web Submission System

The player submission website + admin/reviewer backend + SQLite + server CSV form a **separate project**, not in this repository and not inside the plugin package.

The plugin is only responsible for:

- downloading the catalog CSV via `catalog_url`;
- checking for plugin updates through its own server's update API;
- signature verification and SHA256 checks.

Since Web 1.4.0, the submission form supports separate Tianyi Cloud Drive and Baidu Netdisk links; once approved, it generates one or two catalog records (`server=t` / `server=b`).

Since Web 1.20.0, the admin backend provides an operation audit log (filters + CSV export), data backups (manual zip, daily auto backups keeping the latest 7, upgrade backups keeping the latest 5), read-only backup verification and a storage overview; the public page provides profile discovery, ratings and popular sorting.

Since Web 1.83.0 / 1.84.0, the admin backend also provides a server-side link-health scheduler (Admin → Link Health → Scheduled check, off by default) and a bundled link-health checker (`link_health_checker/`, shipped in the upgrade package; no external gamer520 checkout needed).

## Game Submissions (Repository)

Two ways:

1. **Issue form**: "Submit game" in the web library, or open the [Issue form](https://github.com/hulong1989/freedeckCY/issues/new?template=submit-game.yml) directly. Maintainers merge immediately after adding the `auto-merge` label; there is also a scheduled task every 6 hours.
2. **PR**: copy `submissions/examples/example-pc.json` to `submissions/<platform>-<game-name>.json`, run `python scripts/validate_submissions.py`, and then open a PR.

Submit share links only; do not upload game files. Field definitions and rules are in [submissions/README.md](https://github.com/hulong1989/freedeckCY/blob/main/submissions/README.md).

## Known Issues

- **Download directory not writable**: when the directory saved on the settings page has no write permission, the plugin automatically falls back to `~/Downloads`, avoiding the "Tianyi service not initialized" error.

- **Unstable cloud-drive APIs**: Tianyi's private signatures and Baidu's web APIs may both break as the official implementations change.
- **Baidu login**: after the cookie expires, the QR code must be scanned again; transfers are affected by account space/API quotas/security verification; failure to delete temporary files does not affect already-downloaded files.
- **Cloud saves**: since v0.57.0 upload/restore use pure-Python by default; Node is an optional fallback (not in the default Release). PS1/PS2 memory cards and Switch save directories may still not be splittable per game.
- **Emulators**: first installation requires downloading official packages online; PS1/PS2 BIOS, PS3 firmware, 3DS system files and Switch keys must be provided by the user; 3DS/PS2/PS3 are x86_64 only.
- **DroidDeck**: ARM64 support has not yet been fully verified on real devices.
- **Updates**: requires Web 1.3.0+ to publish a signed manifest; falls back to GitHub only when the server is unavailable. Update packages are always written to `~/Downloads`.
- **Catalog merge**: only entries with "same title + same platform + different cloud drive" are merged; duplicate entries on the same cloud drive remain separate.
- **Engineering debt**: `tianyi_service.py` is still large; the update flow has been extracted, and the install/cloud-save/login flows are still being split out.
- **i18n long tail**: dynamic templates, confirmation modals and Chinese-mode language gating are fixed, but backend error messages / user data may still contain Chinese.

See the "Issue List" section of [docs/ARCHITECTURE.en.md](docs/ARCHITECTURE.en.md) for the complete issue list and priorities.

## License

[BSD 3-Clause](LICENSE) (from the Decky plugin template, original copyright notices retained).

Third-party runtime/dependency licenses, sources and SHA-256 values are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md);
the Decky Plugin Store compatibility checklist, current blockers and submission steps are in [docs/STORE_SUBMISSION.md](docs/STORE_SUBMISSION.md).
This project has **not** been submitted to or approved by the Decky Plugin Store; the manual compliance confirmations in that document (content legality is a hard blocker) must be resolved before any submission.
