# tianyi_http.py - 天翼下载 HTTP 接口与页面路由
#
# 该模块只处理 HTTP 请求与响应格式。

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Dict, Optional

import decky
from aiohttp import web

import config
import store_paths
from tianyi_service import LocalWebNotReadyError, _redact_text


def _json_ok(data: Optional[Dict[str, Any]] = None) -> web.Response:
    """返回统一成功响应。"""
    payload: Dict[str, Any] = {"status": "success"}
    if data:
        payload.update(data)
    return web.json_response(payload)


def _json_error(message: str, status: int = 400, *, reason: str = "", diagnostics: Optional[Dict[str, Any]] = None) -> web.Response:
    """返回统一错误响应。"""
    payload: Dict[str, Any] = {"status": "error", "message": str(message)}
    if reason:
        payload["reason"] = str(reason)
    if diagnostics is not None:
        payload["diagnostics"] = diagnostics
    return web.json_response(payload, status=status)


def _mask_diagnostics(value: Any) -> Any:
    """递归遮蔽诊断中的 token/secret/cookie。"""
    sensitive = ("token", "secret", "cookie", "pwd", "bduss", "stoken", "ptoken", "sign", "randsk")
    if isinstance(value, dict):
        masked = {}
        for key, item in value.items():
            key_text = str(key)
            if any(token in key_text.lower() for token in sensitive):
                masked[key_text] = "<redacted>"
            else:
                masked[key_text] = _mask_diagnostics(item)
        return masked
    if isinstance(value, list):
        return [_mask_diagnostics(item) for item in value]
    if isinstance(value, str):
        return _redact_text(value)
    return value


def _json_error_from_exception(exc: Exception, status: int = 400) -> web.Response:
    """把异常转换为统一错误响应，并尽量透传（已脱敏的）诊断信息。"""
    diagnostics = getattr(exc, "diagnostics", None)
    if isinstance(diagnostics, dict):
        diagnostics = _mask_diagnostics(diagnostics)
    else:
        diagnostics = None
    # 错误信息也可能带 cookie/token/HOME（例如底层 HTTP 异常文本），返回前统一脱敏。
    safe_message = _redact_text(str(exc))[:1200]
    try:
        safe_detail = _redact_text(f"{exc} | {diagnostics if diagnostics else ''}")[:1200]
        config.logger.error("Tianyi HTTP error status=%s detail=%s", status, safe_detail)
    except Exception:
        pass
    return _json_error(safe_message, status=status, diagnostics=diagnostics)


def _local_web_error(exc: LocalWebNotReadyError, status: int = 503) -> web.Response:
    """本地网页未就绪错误：reason/diagnostics 同样按敏感字段脱敏。"""
    return _json_error(
        _redact_text(str(exc)) or "本地网页服务未就绪",
        status=status,
        reason=exc.reason,
        diagnostics=_mask_diagnostics(dict(exc.diagnostics or {})),
    )


def _ui_root() -> Optional[Path]:
    """解析游戏库页面静态目录。"""
    plugin_dir = getattr(decky, "DECKY_PLUGIN_DIR", None)
    if not plugin_dir:
        return None
    # defaults/tianyi_library_ui 优先；Store 构建会把 defaults/ 内容铺平到插件根。
    root = store_paths.resolve_defaults_path(Path(plugin_dir).resolve(), "tianyi_library_ui")
    if root.is_dir():
        return root
    return None


def _safe_asset_path(root: Path, req_path: str) -> Optional[Path]:
    """安全解析静态资源路径，防止越界读取。"""
    normalized = (req_path or "").replace("\\", "/").strip("/")
    if not normalized:
        normalized = "index.html"
    target = (root / normalized).resolve()
    try:
        if os.path.commonpath([str(root), str(target)]) != str(root):
            return None
    except Exception:
        return None
    if not target.is_file():
        return None
    return target


def _service(plugin: Any):
    service = getattr(plugin, "tianyi_service", None)
    if service is None:
        raise RuntimeError("天翼服务未初始化")
    return service


async def _serve_ui_file(filename: str) -> web.StreamResponse:
    root = _ui_root()
    if root is None:
        return _json_error("未找到游戏库页面资源，请确认 defaults/tianyi_library_ui", 503)
    target = _safe_asset_path(root, filename)
    if target is None:
        return _json_error(f"页面资源缺失: {filename}", 503)
    return web.FileResponse(target)


async def handle_library_index(request: web.Request, plugin: Any) -> web.StreamResponse:
    """返回游戏库首页。"""
    return await _serve_ui_file("index.html")


async def handle_login_bridge_index(request: web.Request, plugin: Any) -> web.StreamResponse:
    """返回登录桥接页。"""
    return await _serve_ui_file("login_bridge.html")


async def handle_library_static(request: web.Request, plugin: Any) -> web.StreamResponse:
    """返回游戏库静态资源。"""
    root = _ui_root()
    if root is None:
        return _json_error("未找到游戏库静态资源", 503)
    req_path = request.match_info.get("path", "")
    target = _safe_asset_path(root, req_path)
    if target is None:
        # 前端路由回退到 index.html
        target = _safe_asset_path(root, "index.html")
        if target is None:
            return _json_error("页面资源不存在", 404)
    return web.FileResponse(target)


async def handle_state(request: web.Request, plugin: Any) -> web.Response:
    """获取面板状态。"""
    try:
        data = await _service(plugin).get_panel_state()
        tasks = data.get("tasks", []) if isinstance(data, dict) else []
        plan = data.get("plan", {}) if isinstance(data, dict) else {}
        # 本地网页需要 settings/login 来决定目录与登录提示，之前只回 tasks 导致前端恒为空。
        settings = data.get("settings", {}) if isinstance(data, dict) else {}
        login = data.get("login", {}) if isinstance(data, dict) else {}
        catalog = data.get("catalog", {}) if isinstance(data, dict) else {}
        return _json_ok(
            {
                "data": {
                    "tasks": tasks,
                    "plan": plan,
                    "settings": settings,
                    "login": login,
                    "catalog": catalog,
                }
            }
        )
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_check(request: web.Request, plugin: Any) -> web.Response:
    """校验登录态。"""
    try:
        ok, account, message = await _service(plugin).check_login_state()
        return _json_ok({"data": {"logged_in": ok, "user_account": account, "message": message}})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_manual(request: web.Request, plugin: Any) -> web.Response:
    """手动保存 cookie。"""
    try:
        body = await request.json()
        cookie = str(body.get("cookie", "")).strip()
        user_account = str(body.get("user_account", "")).strip()
        data = await _service(plugin).save_manual_cookie(cookie, user_account)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_login_clear(request: web.Request, plugin: Any) -> web.Response:
    """清理登录态。"""
    try:
        data = await _service(plugin).clear_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_capture_start(request: web.Request, plugin: Any) -> web.Response:
    """启动登录态自动采集。"""
    try:
        body = await request.json()
    except Exception:
        body = {}

    try:
        timeout_seconds = int(body.get("timeout_seconds", 240))
    except Exception:
        timeout_seconds = 240

    try:
        data = await _service(plugin).start_login_capture(timeout_seconds=timeout_seconds)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_capture_status(request: web.Request, plugin: Any) -> web.Response:
    """查询登录态自动采集状态。"""
    try:
        data = await _service(plugin).get_login_capture_status()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_capture_stop(request: web.Request, plugin: Any) -> web.Response:
    """停止登录态自动采集。"""
    try:
        data = await _service(plugin).stop_login_capture()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_qr_start(request: web.Request, plugin: Any) -> web.Response:
    """启动二维码登录。"""
    try:
        data = await _service(plugin).start_qr_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_qr_status(request: web.Request, plugin: Any) -> web.Response:
    """轮询二维码登录状态。"""
    session_id = str(request.query.get("session_id", "")).strip()
    poll_flag = str(request.query.get("poll", "1")).strip().lower()
    try:
        if poll_flag in {"0", "false", "no"}:
            data = await _service(plugin).get_qr_login_state()
        else:
            data = await _service(plugin).poll_qr_login(session_id=session_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_qr_stop(request: web.Request, plugin: Any) -> web.Response:
    """停止二维码登录。"""
    try:
        body = await request.json()
    except Exception:
        body = {}
    session_id = str(body.get("session_id", "")).strip()

    try:
        data = await _service(plugin).stop_qr_login(session_id=session_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_login_qr_image(request: web.Request, plugin: Any) -> web.Response:
    """返回二维码图片。"""
    session_id = str(request.query.get("session_id", "")).strip()
    try:
        data, content_type = await _service(plugin).get_qr_login_image(session_id=session_id)
        return web.Response(body=data, content_type=content_type)
    except Exception as exc:
        return _json_error_from_exception(exc, 400)


async def handle_login_redirect(request: web.Request, plugin: Any) -> web.Response:
    """重定向到本地登录桥接页。"""
    try:
        url = await _service(plugin).get_login_url()
        raise web.HTTPFound(url)
    except LocalWebNotReadyError as exc:
        return _local_web_error(exc)
    except web.HTTPException:
        raise
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_catalog(request: web.Request, plugin: Any) -> web.Response:
    """查询目录列表。"""
    try:
        query = str(request.query.get("q", "")).strip()
        page = int(request.query.get("page", "1"))
        page_size = int(request.query.get("page_size", request.query.get("pageSize", "0")))
        platform = str(request.query.get("platform", "")).strip()
        category = str(request.query.get("category", "")).strip()
        sort = str(request.query.get("sort", "")).strip()
        seed = str(request.query.get("seed", "")).strip()
        kwargs = {
            "platform": platform,
            "category": category,
            "sort": sort,
        }
        if seed:
            kwargs["seed"] = seed
        data = await _service(plugin).list_catalog(
            query,
            page,
            page_size,
            **kwargs,
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_catalog_rollback(request: web.Request, plugin: Any) -> web.Response:
    """回滚到最近一次目录备份（P2-6）。"""
    if not _catalog_http_import_enabled():
        return _json_error("目录回滚 HTTP 默认关闭；请在插件设置中使用（或显式设置 FREEDECKCY_ALLOW_CATALOG_HTTP=1）", 403)
    try:
        data = await _service(plugin).rollback_catalog()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)

def _catalog_http_import_enabled() -> bool:
    """HTTP catalog import/rollback is opt-in; native QAM uses RPC instead."""
    return str(os.environ.get("FREEDECKCY_ALLOW_CATALOG_HTTP", "") or "").strip().lower() in {"1", "true", "yes", "on"}


async def handle_catalog_import(request: web.Request, plugin: Any) -> web.Response:
    """手动导入本地目录 CSV（P2-6）：校验、备份旧清单、原子替换。"""
    if not _catalog_http_import_enabled():
        return _json_error("目录导入 HTTP 默认关闭；请在插件设置中使用（或显式设置 FREEDECKCY_ALLOW_CATALOG_HTTP=1）", 403)
    try:
        body = await request.json()
        if not isinstance(body, dict):
            body = {}
        dry_run = bool(body.get("dry_run", False))
        path = str(body.get("path", "") or "").strip()
        data = await _service(plugin).import_catalog_csv(path, dry_run=dry_run)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)

async def handle_cover_image(request: web.Request, plugin: Any) -> web.Response:
    """封面本地代理：磁盘缓存，减少 QAM 直连 CDN 的卡顿。"""
    url = str(request.query.get("url", "") or "").strip()
    try:
        data, content_type = await _service(plugin).fetch_cover_image(url)
    except Exception as exc:
        return web.Response(status=404, text=f"cover unavailable: {_redact_text(str(exc))}")
    return web.Response(
        body=data,
        content_type=content_type,
        headers={"Cache-Control": "public, max-age=604800"},
    )


async def handle_catalog_cover(request: web.Request, plugin: Any) -> web.Response:
    """按标题解析游戏封面。"""
    try:
        game_id = str(request.query.get("game_id", "")).strip()
        title = str(request.query.get("title", "")).strip()
        categories = str(request.query.get("categories", "")).strip()
        data = await _service(plugin).resolve_catalog_cover(game_id=game_id, title=title, categories=categories)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_games(request: web.Request, plugin: Any) -> web.Response:
    """已安装游戏列表。"""
    try:
        data = await _service(plugin).list_installed_games()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_launch(request: web.Request, plugin: Any) -> web.Response:
    """通过 Steam 启动已安装游戏。"""
    try:
        body = await request.json()
        data = await _service(plugin).launch_installed_game(str(body.get("game_id", "")))
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_open_folder(request: web.Request, plugin: Any) -> web.Response:
    """打开已安装游戏目录。"""
    try:
        body = await request.json()
        data = await _service(plugin).open_installed_folder(str(body.get("game_id", "")))
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_storage_options(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).get_storage_options()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_scan(request: web.Request, plugin: Any) -> web.Response:
    """扫描安装目录，补回已安装游戏。"""
    try:
        data = await _service(plugin).scan_installed_games()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_updates(request: web.Request, plugin: Any) -> web.Response:
    """检查已安装游戏是否有可用更新。"""
    try:
        data = await _service(plugin).check_installed_updates()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_update(request: web.Request, plugin: Any) -> web.Response:
    """下载并安装指定已安装游戏的更新。"""
    try:
        body = await request.json()
    except Exception:
        return _json_error("请求体需为 JSON")
    if not isinstance(body, dict):
        return _json_error("请求体需为 JSON 对象")
    game_id = str(body.get("game_id", "") or "").strip()
    if not game_id:
        return _json_error("缺少 game_id")
    try:
        data = await _service(plugin).update_installed_game(game_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_installed_uninstall(request: web.Request, plugin: Any) -> web.Response:
    """卸载已安装游戏（可选回收 Proton 前缀）。"""
    try:
        body = await request.json()
        data = await _service(plugin).uninstall_installed_game(
            game_id=str(body.get("game_id", "")),
            install_path=str(body.get("install_path", "")),
            delete_files=bool(body.get("delete_files", True)),
            delete_compatdata=bool(body.get("delete_compatdata", False)),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_diagnostics(request: web.Request, plugin: Any) -> web.Response:
    """诊断信息（JSON）。"""
    try:
        data = await _service(plugin).get_diagnostics()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_diagnostics_run(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).run_diagnostics(include_network=True)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_diagnostics_export(request: web.Request, plugin: Any) -> web.Response:
    """诊断包（zip 下载）。"""
    try:
        payload = await _service(plugin).export_diagnostics()
        return web.Response(
            body=payload,
            content_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="freedeckcy-diagnostics.zip"'},
        )
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_update_check(request: web.Request, plugin: Any) -> web.Response:
    """检查 GitHub 最新 release。"""
    try:
        data = await _service(plugin).check_update()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_qr_start(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).start_baidu_qr_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_qr_poll(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).poll_baidu_qr_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_qr_cancel(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).cancel_baidu_qr_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_clear(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).clear_baidu_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_openapi_authorize_url(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).get_baidu_openapi_authorize_url()
        return _json_ok({"data": data, "url": str(data.get("url", "") or "")})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_openapi_app(request: web.Request, plugin: Any) -> web.Response:
    try:
        body = await request.json()
        data = await _service(plugin).set_baidu_openapi_app(
            str(body.get("app_key", "") or ""),
            str(body.get("secret_key", "") or ""),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_openapi_exchange(request: web.Request, plugin: Any) -> web.Response:
    try:
        body = await request.json()
        data = await _service(plugin).exchange_baidu_openapi_code(str(body.get("code", "") or ""))
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_baidu_openapi_clear(request: web.Request, plugin: Any) -> web.Response:
    try:
        data = await _service(plugin).clear_baidu_openapi_login()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_settings_get(request: web.Request, plugin: Any) -> web.Response:
    """读取设置。"""
    try:
        data = await _service(plugin).get_settings()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_settings_set(request: web.Request, plugin: Any) -> web.Response:
    """保存设置。"""
    try:
        body = await request.json()
        data = await _service(plugin).update_settings(
            download_dir=body.get("download_dir"),
            install_dir=body.get("install_dir"),
            split_count=body.get("split_count"),
            page_size=body.get("page_size"),
            auto_delete_package=body.get("auto_delete_package"),
            auto_install=body.get("auto_install"),
            auto_restart_steam=body.get("auto_restart_steam"),
            proton_tool=body.get("proton_tool"),
            auto_check_updates=body.get("auto_check_updates"),
            cloud_save_auto_upload=body.get("cloud_save_auto_upload"),
            cloud_save_include_emulators=body.get("cloud_save_include_emulators"),
            catalog_url=body.get("catalog_url"),
            community_nickname=body.get("community_nickname"),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_cloud_save_upload_start(request: web.Request, plugin: Any) -> web.Response:
    """启动云存档上传任务。"""
    try:
        data = await _service(plugin).start_cloud_save_upload()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_cloud_save_upload_status(request: web.Request, plugin: Any) -> web.Response:
    """查询云存档上传任务状态。"""
    try:
        data = await _service(plugin).get_cloud_save_upload_status()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_cloud_save_restore_list(request: web.Request, plugin: Any) -> web.Response:
    """查询可恢复云存档版本。"""
    try:
        data = await _service(plugin).list_cloud_save_restore_options()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_cloud_save_restore_entries(request: web.Request, plugin: Any) -> web.Response:
    """读取指定版本可选存档项。"""
    try:
        body = await request.json()
        data = await _service(plugin).list_cloud_save_restore_entries(
            game_id=str(body.get("game_id", "")).strip(),
            game_key=str(body.get("game_key", "")).strip(),
            game_title=str(body.get("game_title", "")).strip(),
            version_name=str(body.get("version_name", "")).strip(),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        try:
            await _service(plugin).mark_cloud_save_restore_failed(f"读取存档项失败：{exc}")
        except Exception:
            pass
        return _json_error_from_exception(exc)


async def handle_cloud_save_restore_plan(request: web.Request, plugin: Any) -> web.Response:
    """生成云存档恢复计划（冲突探测）。"""
    try:
        body = await request.json()
        selected_entry_ids = body.get("selected_entry_ids", [])
        if not isinstance(selected_entry_ids, list):
            selected_entry_ids = []
        data = await _service(plugin).plan_cloud_save_restore(
            game_id=str(body.get("game_id", "")).strip(),
            game_key=str(body.get("game_key", "")).strip(),
            game_title=str(body.get("game_title", "")).strip(),
            version_name=str(body.get("version_name", "")).strip(),
            selected_entry_ids=[str(item) for item in selected_entry_ids if str(item).strip()],
            target_dir=str(body.get("target_dir", "")).strip(),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        try:
            await _service(plugin).mark_cloud_save_restore_failed(f"生成恢复计划失败：{exc}")
        except Exception:
            pass
        return _json_error_from_exception(exc)


async def handle_cloud_save_restore_apply(request: web.Request, plugin: Any) -> web.Response:
    """执行云存档恢复计划（支持 overwrite / skip / keep_both 冲突策略）。"""
    try:
        body = await request.json()
        conflict_policy = str(body.get("conflict_policy", "overwrite") or "overwrite").strip()
        data = await _service(plugin).apply_cloud_save_restore(
            plan_id=str(body.get("plan_id", "")).strip(),
            confirm_overwrite=bool(body.get("confirm_overwrite", False)),
            conflict_policy=conflict_policy or "overwrite",
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_cloud_save_restore_status(request: web.Request, plugin: Any) -> web.Response:
    """读取云存档恢复任务状态。"""
    try:
        data = await _service(plugin).get_cloud_save_restore_status()
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_create_download(request: web.Request, plugin: Any) -> web.Response:
    """创建下载任务。"""
    try:
        body = await request.json()
        game_id = str(body.get("game_id", "")).strip()
        share_url = str(body.get("share_url", "")).strip()
        file_ids = body.get("file_ids", [])
        if not isinstance(file_ids, list):
            file_ids = []
        data = await _service(plugin).start_install(
            game_id=game_id,
            share_url=share_url,
            file_ids=file_ids,
            split_count=body.get("split_count"),
            download_dir=body.get("download_dir"),
            install_dir=body.get("install_dir"),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_prepare_install(request: web.Request, plugin: Any) -> web.Response:
    """安装前探针与确认数据。"""
    try:
        body = await request.json()
        game_id = str(body.get("game_id", "")).strip()
        share_url = str(body.get("share_url", "")).strip()
        file_ids = body.get("file_ids", [])
        if not isinstance(file_ids, list):
            file_ids = []
        data = await _service(plugin).prepare_install(
            game_id=game_id,
            share_url=share_url,
            file_ids=file_ids,
            download_dir=body.get("download_dir"),
            install_dir=body.get("install_dir"),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_start_install(request: web.Request, plugin: Any) -> web.Response:
    """确认后开始下载与安装流程。"""
    try:
        body = await request.json()
        game_id = str(body.get("game_id", "")).strip()
        share_url = str(body.get("share_url", "")).strip()
        file_ids = body.get("file_ids", [])
        if not isinstance(file_ids, list):
            file_ids = []
        data = await _service(plugin).start_install(
            game_id=game_id,
            share_url=share_url,
            file_ids=file_ids,
            split_count=body.get("split_count"),
            download_dir=body.get("download_dir"),
            install_dir=body.get("install_dir"),
        )
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_tasks(request: web.Request, plugin: Any) -> web.Response:
    """查询任务状态。"""
    try:
        tasks = await _service(plugin).refresh_tasks(sync_aria2=True)
        return _json_ok({"data": {"tasks": tasks}})
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


async def handle_pause(request: web.Request, plugin: Any) -> web.Response:
    """暂停任务。"""
    try:
        body = await request.json()
        task_id = str(body.get("task_id", "")).strip()
        data = await _service(plugin).pause_task(task_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_resume(request: web.Request, plugin: Any) -> web.Response:
    """恢复任务。"""
    try:
        body = await request.json()
        task_id = str(body.get("task_id", "")).strip()
        data = await _service(plugin).resume_task(task_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_remove(request: web.Request, plugin: Any) -> web.Response:
    """移除任务。"""
    try:
        body = await request.json()
        task_id = str(body.get("task_id", "")).strip()
        data = await _service(plugin).remove_task(task_id)
        return _json_ok({"data": data})
    except Exception as exc:
        return _json_error_from_exception(exc)


async def handle_login_url(request: web.Request, plugin: Any) -> web.Response:
    """获取本地登录桥接地址。"""
    try:
        url = await _service(plugin).get_login_url()
        return _json_ok({"data": {"url": url}, "url": url})
    except LocalWebNotReadyError as exc:
        return _local_web_error(exc)
    except Exception as exc:
        return _json_error_from_exception(exc, 500)


def _bind_handler(handler: Any, plugin: Any) -> Any:
    """把 ``(request, plugin)`` 处理函数绑定成 aiohttp 的异步 handler。

    aiohttp 3.14 起注册路由时会检查 handler 是否为协程函数，同步 lambda 会触发
    “Bare functions are deprecated” DeprecationWarning；异步闭包在 3.10+ 均受支持。
    """

    async def _handler(request: web.Request) -> web.StreamResponse:
        return await handler(request, plugin)

    return _handler


def setup_routes(app: web.Application, plugin: Any) -> None:
    """挂载天翼相关路由。"""
    # 本地网页与静态资源
    app.router.add_get("/tianyi/library", _bind_handler(handle_library_index, plugin))
    app.router.add_get("/tianyi/library/login-bridge", _bind_handler(handle_login_bridge_index, plugin))
    app.router.add_get("/tianyi/library/{path:.*}", _bind_handler(handle_library_static, plugin))

    # 业务 API
    app.router.add_get("/api/tianyi/state", _bind_handler(handle_state, plugin))
    app.router.add_get("/api/tianyi/login-url", _bind_handler(handle_login_url, plugin))
    app.router.add_get("/api/tianyi/login", _bind_handler(handle_login_redirect, plugin))
    app.router.add_post("/api/tianyi/login/check", _bind_handler(handle_login_check, plugin))
    app.router.add_post("/api/tianyi/login/manual", _bind_handler(handle_login_manual, plugin))
    app.router.add_post("/api/tianyi/login/clear", _bind_handler(handle_login_clear, plugin))
    app.router.add_post("/api/tianyi/baidu/qr/start", _bind_handler(handle_baidu_qr_start, plugin))
    app.router.add_get("/api/tianyi/baidu/qr/poll", _bind_handler(handle_baidu_qr_poll, plugin))
    app.router.add_post("/api/tianyi/baidu/qr/cancel", _bind_handler(handle_baidu_qr_cancel, plugin))
    app.router.add_post("/api/tianyi/baidu/clear", _bind_handler(handle_baidu_clear, plugin))
    app.router.add_get("/api/tianyi/baidu/openapi/authorize-url", _bind_handler(handle_baidu_openapi_authorize_url, plugin))
    app.router.add_post("/api/tianyi/baidu/openapi/app", _bind_handler(handle_baidu_openapi_app, plugin))
    app.router.add_post("/api/tianyi/baidu/openapi/exchange", _bind_handler(handle_baidu_openapi_exchange, plugin))
    app.router.add_post("/api/tianyi/baidu/openapi/clear", _bind_handler(handle_baidu_openapi_clear, plugin))

    app.router.add_post("/api/tianyi/login/capture/start", _bind_handler(handle_login_capture_start, plugin))
    app.router.add_get("/api/tianyi/login/capture/status", _bind_handler(handle_login_capture_status, plugin))
    app.router.add_post("/api/tianyi/login/capture/stop", _bind_handler(handle_login_capture_stop, plugin))
    app.router.add_post("/api/tianyi/login/qr/start", _bind_handler(handle_login_qr_start, plugin))
    app.router.add_get("/api/tianyi/login/qr/status", _bind_handler(handle_login_qr_status, plugin))
    app.router.add_post("/api/tianyi/login/qr/stop", _bind_handler(handle_login_qr_stop, plugin))
    app.router.add_get("/api/tianyi/login/qr/image", _bind_handler(handle_login_qr_image, plugin))

    app.router.add_get("/api/tianyi/catalog", _bind_handler(handle_catalog, plugin))
    app.router.add_post("/api/tianyi/catalog/import", _bind_handler(handle_catalog_import, plugin))
    app.router.add_post("/api/tianyi/catalog/rollback", _bind_handler(handle_catalog_rollback, plugin))
    app.router.add_get("/api/tianyi/catalog/cover", _bind_handler(handle_catalog_cover, plugin))
    app.router.add_get("/api/tianyi/cover-image", _bind_handler(handle_cover_image, plugin))
    app.router.add_get("/api/tianyi/installed", _bind_handler(handle_installed_games, plugin))
    app.router.add_post("/api/tianyi/installed/launch", _bind_handler(handle_installed_launch, plugin))
    app.router.add_post("/api/tianyi/installed/open-folder", _bind_handler(handle_installed_open_folder, plugin))
    app.router.add_post("/api/tianyi/installed/uninstall", _bind_handler(handle_installed_uninstall, plugin))
    app.router.add_post("/api/tianyi/installed/scan", _bind_handler(handle_installed_scan, plugin))
    app.router.add_get("/api/tianyi/installed/updates", _bind_handler(handle_installed_updates, plugin))
    app.router.add_post("/api/tianyi/installed/update", _bind_handler(handle_installed_update, plugin))
    app.router.add_get("/api/tianyi/storage/options", _bind_handler(handle_storage_options, plugin))
    app.router.add_get("/api/tianyi/diagnostics", _bind_handler(handle_diagnostics, plugin))
    app.router.add_get("/api/tianyi/diagnostics/export", _bind_handler(handle_diagnostics_export, plugin))
    app.router.add_post("/api/tianyi/diagnostics/run", _bind_handler(handle_diagnostics_run, plugin))
    app.router.add_get("/api/tianyi/update-check", _bind_handler(handle_update_check, plugin))
    app.router.add_get("/api/tianyi/settings", _bind_handler(handle_settings_get, plugin))
    app.router.add_post("/api/tianyi/settings", _bind_handler(handle_settings_set, plugin))
    app.router.add_post("/api/tianyi/cloud-save/upload/start", _bind_handler(handle_cloud_save_upload_start, plugin))
    app.router.add_get("/api/tianyi/cloud-save/upload/status", _bind_handler(handle_cloud_save_upload_status, plugin))
    app.router.add_get("/api/tianyi/cloud-save/restore/list", _bind_handler(handle_cloud_save_restore_list, plugin))
    app.router.add_post("/api/tianyi/cloud-save/restore/entries", _bind_handler(handle_cloud_save_restore_entries, plugin))
    app.router.add_post("/api/tianyi/cloud-save/restore/plan", _bind_handler(handle_cloud_save_restore_plan, plugin))
    app.router.add_post("/api/tianyi/cloud-save/restore/apply", _bind_handler(handle_cloud_save_restore_apply, plugin))
    app.router.add_get("/api/tianyi/cloud-save/restore/status", _bind_handler(handle_cloud_save_restore_status, plugin))

    app.router.add_post("/api/tianyi/install/prepare", _bind_handler(handle_prepare_install, plugin))
    app.router.add_post("/api/tianyi/install/start", _bind_handler(handle_start_install, plugin))
    app.router.add_post("/api/tianyi/download/create", _bind_handler(handle_create_download, plugin))
    app.router.add_get("/api/tianyi/download/tasks", _bind_handler(handle_tasks, plugin))
    app.router.add_post("/api/tianyi/download/pause", _bind_handler(handle_pause, plugin))
    app.router.add_post("/api/tianyi/download/resume", _bind_handler(handle_resume, plugin))
    app.router.add_post("/api/tianyi/download/remove", _bind_handler(handle_remove, plugin))
