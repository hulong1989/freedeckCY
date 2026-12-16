"""封面/HLTB 域：封面缓存、Steam 封面解析、ProtonDB/HLTB 查询。

从 tianyi_service.TianyiService 拆出的封面域（P0 渐进拆分，阶段 3C-2）。
不反向导入 tianyi_service，也不 import 其它 *_flow 模块。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import aiohttp
import config
from yarl import URL

from service_common import (
    _format_hours_value,
    _now_wall_ts,
    _redact_text,
    _safe_int,
)
from tianyi_client import build_tls_context, make_aiohttp_connector

CATALOG_COVER_CACHE_TTL_SECONDS = 7 * 24 * 3600

CATALOG_COVER_NEGATIVE_TTL_SECONDS = 1800

CATALOG_COVER_HTTP_TIMEOUT_SECONDS = 6.0

CATALOG_COVER_SEARCH_LIMIT = 8

PROTONDB_HTTP_TIMEOUT_SECONDS = 4.5

HLTB_CACHE_TTL_SECONDS = 7 * 24 * 3600

HLTB_NEGATIVE_TTL_SECONDS = 60

HLTB_HTTP_TIMEOUT_SECONDS = 4.0

HLTB_SEARCH_LIMIT = 12

HLTB_TOKEN_URL = "https://howlongtobeat.com/api/finder/init"

HLTB_SEARCH_URL = "https://howlongtobeat.com/api/finder"

HLTB_LEGACY_SEARCH_URL = "https://howlongtobeat.com/api/search"

class CoverFlowMixin:
    """Domain mixin; inherited by TianyiService."""

    def _load_cover_cache(self) -> None:
        """加载封面磁盘缓存（仅保留未过期项）。"""
        path = str(getattr(self, "_cover_cache_path", "") or "").strip()
        if not path or not os.path.isfile(path):
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                payload = json.load(fh)
        except Exception as exc:
            config.logger.warning("读取封面缓存失败: %s", exc)
            return
        if not isinstance(payload, dict):
            return
        now_ts = _now_wall_ts()
        loaded = 0
        for key, value in payload.items():
            if not isinstance(value, dict):
                continue
            try:
                expires_at = int(value.get("expires_at", 0) or 0)
            except Exception:
                expires_at = 0
            if expires_at <= now_ts:
                continue
            self._catalog_cover_cache[str(key)] = value
            loaded += 1
        if loaded:
            config.logger.info("已加载封面缓存: %s 条", loaded)

    def _save_cover_cache(self) -> None:
        """把封面缓存原子写回磁盘。"""
        path = str(getattr(self, "_cover_cache_path", "") or "").strip()
        if not path:
            return
        try:
            payload = {
                key: value
                for key, value in self._catalog_cover_cache.items()
                if isinstance(value, dict)
            }
            os.makedirs(os.path.dirname(path), exist_ok=True)
            tmp_path = f"{path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh, ensure_ascii=False)
            try:
                os.chmod(tmp_path, 0o600)
            except Exception:
                pass
            os.replace(tmp_path, path)
        except Exception as exc:
            config.logger.warning("写入封面缓存失败: %s", exc)

    def _catalog_entry_cover(self, game_id: str) -> Dict[str, Any]:
        """目录/封面索引里自带的封面（无需联网）。"""
        target = str(game_id or "").strip()
        if not target:
            return {}
        entry = self.catalog.get_by_game_id(target)
        if entry is None:
            return {}
        app_id = max(0, _safe_int(entry.steam_appid, 0))
        cover_url = str(entry.cover_url or "").strip()
        square_url = str(entry.cover_portrait_url or "").strip()
        if app_id > 0 and (not cover_url or not square_url):
            if not square_url:
                square_url = self._build_store_square_cover_url(app_id)
            if not cover_url:
                cover_url = f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/header.jpg"
        if not cover_url and not square_url:
            return {}
        return {
            "cover_url": cover_url,
            "square_cover_url": square_url,
            "source": "catalog",
            "matched_title": str(entry.title or ""),
            "app_id": app_id,
            "protondb_tier": "",
            "cached": True,
        }

    async def resolve_catalog_cover(
        self,
        *,
        game_id: str = "",
        title: str = "",
        categories: str = "",
    ) -> Dict[str, Any]:
        """按游戏标题解析封面 URL（优先 Steam 商店），并做内存缓存。"""
        static_cover = self._catalog_entry_cover(game_id)
        if static_cover:
            return static_cover

        cache_key = str(game_id or title or "").strip().lower()
        now_ts = _now_wall_ts()
        if not cache_key:
            return {
                "cover_url": "",
                "square_cover_url": "",
                "source": "",
                "matched_title": "",
                "app_id": 0,
                "protondb_tier": "",
                "cached": False,
            }

        async with self._catalog_cover_lock:
            cached = self._catalog_cover_cache.get(cache_key)
            if isinstance(cached, dict) and int(cached.get("expires_at", 0)) > now_ts:
                return {
                    "cover_url": str(cached.get("cover_url", "") or ""),
                    "square_cover_url": str(cached.get("square_cover_url", "") or ""),
                    "source": str(cached.get("source", "") or ""),
                    "matched_title": str(cached.get("matched_title", "") or ""),
                    "app_id": _safe_int(cached.get("app_id"), 0),
                    "protondb_tier": str(cached.get("protondb_tier", "") or ""),
                    "cached": True,
                }

        cover_url = ""
        square_cover_url = ""
        source = ""
        matched_title = ""
        app_id = 0
        protondb_tier = ""
        terms = self._build_catalog_cover_terms(title=title, categories=categories)

        if terms:
            try:
                ssl_context, _ = self._build_qr_ssl_context()
                timeout = aiohttp.ClientTimeout(total=CATALOG_COVER_HTTP_TIMEOUT_SECONDS)
                connector = aiohttp.TCPConnector(ssl=ssl_context)
                async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
                    for term in terms:
                        search_url = str(
                            URL("https://store.steampowered.com/api/storesearch/").with_query(
                                {"term": term, "l": "schinese", "cc": "cn"}
                            )
                        )
                        headers = {
                            "Accept": "application/json, text/plain, */*",
                            "User-Agent": "Mozilla/5.0 (freedeckCY/1.0; +https://cloud.189.cn)",
                            "Referer": "https://store.steampowered.com/",
                        }
                        try:
                            async with session.get(search_url, headers=headers) as resp:
                                if int(resp.status) != 200:
                                    continue
                                payload = await resp.json(content_type=None)
                        except Exception:
                            continue

                        items = payload.get("items") if isinstance(payload, dict) else []
                        resolved = self._pick_catalog_cover_candidate(term=term, items=items)
                        if not resolved:
                            continue
                        cover_url = str(resolved.get("cover_url", "") or "").strip()
                        matched_title = str(resolved.get("matched_title", "") or "").strip()
                        source = str(resolved.get("source", "") or "").strip()
                        app_id = _safe_int(resolved.get("app_id"), 0)
                        if cover_url or app_id > 0:
                            square_cover_url = self._build_store_square_cover_url(app_id)
                            if app_id > 0:
                                proton_summary = await self._fetch_protondb_summary(session=session, app_id=app_id)
                                protondb_tier = str(proton_summary.get("tier", "") or "").strip()
                            break
            except Exception as exc:
                config.logger.warning("解析游戏封面失败: title=%s error=%s", title, exc)

        has_positive_payload = bool(cover_url or square_cover_url or app_id > 0 or protondb_tier)
        expires_at = now_ts + (
            CATALOG_COVER_CACHE_TTL_SECONDS if has_positive_payload else CATALOG_COVER_NEGATIVE_TTL_SECONDS
        )
        cache_value = {
            "cover_url": cover_url,
            "square_cover_url": square_cover_url,
            "source": source,
            "matched_title": matched_title,
            "app_id": int(app_id),
            "protondb_tier": protondb_tier,
            "expires_at": int(expires_at),
        }
        async with self._catalog_cover_lock:
            self._catalog_cover_cache[cache_key] = cache_value
        try:
            await asyncio.to_thread(self._save_cover_cache)
        except Exception as exc:
            config.logger.warning("保存封面缓存失败: %s", exc)

        return {
            "cover_url": cover_url,
            "square_cover_url": square_cover_url,
            "source": source,
            "matched_title": matched_title,
            "app_id": int(app_id),
            "protondb_tier": protondb_tier,
            "cached": False,
        }

    def _build_catalog_cover_terms(self, *, title: str, categories: str = "") -> List[str]:
        """生成封面检索候选词，优先英文名。"""
        raw_title = str(title or "").strip()
        raw_categories = str(categories or "").strip()
        if not raw_title:
            return []

        def sanitize(value: str) -> str:
            text = str(value or "").strip()
            text = re.sub(r"\s+", " ", text)
            text = re.sub(r"(?i)\b(v|ver|version)\s*\d+(?:\.\d+){0,3}\b", "", text).strip()
            text = re.sub(r"\s+", " ", text).strip()
            return text

        parts = [sanitize(raw_title)]
        parts.extend(sanitize(part) for part in re.split(r"[\/／|｜]+", raw_title))
        if raw_categories:
            parts.extend(sanitize(part) for part in re.split(r"[\/／|｜,，]+", raw_categories))

        ascii_parts = [part for part in parts if re.search(r"[A-Za-z]", part)]
        ordered: List[str] = []
        for value in ascii_parts + parts:
            if not value:
                continue
            if value not in ordered:
                ordered.append(value)
        return ordered[:6]

    def _normalize_cover_text(self, value: str) -> str:
        text = str(value or "").lower()
        text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
        return " ".join(text.split())

    def _pick_catalog_cover_candidate(self, *, term: str, items: Any) -> Optional[Dict[str, Any]]:
        if not isinstance(items, list) or not items:
            return None

        query_norm = self._normalize_cover_text(term)
        query_tokens = set(query_norm.split()) if query_norm else set()
        best_score = -1
        best: Optional[Dict[str, str]] = None

        for item in items[:CATALOG_COVER_SEARCH_LIMIT]:
            if not isinstance(item, dict):
                continue
            cover_url = self._extract_store_cover_url(item)
            app_id = self._extract_store_app_id(item)
            if not cover_url:
                continue
            name = str(item.get("name", "") or "").strip()
            name_norm = self._normalize_cover_text(name)
            name_tokens = set(name_norm.split()) if name_norm else set()

            score = 1
            if query_norm and name_norm:
                if query_norm == name_norm:
                    score += 120
                elif query_norm in name_norm or name_norm in query_norm:
                    score += 80
            if query_tokens and name_tokens:
                score += len(query_tokens & name_tokens) * 12

            if score > best_score:
                best_score = score
                best = {
                    "cover_url": cover_url,
                    "matched_title": name,
                    "source": "steam_store_search",
                    "app_id": int(app_id),
                }

        return best

    def _extract_store_app_id(self, item: Dict[str, Any]) -> int:
        app_id = _safe_int(item.get("id"), 0)
        if app_id <= 0:
            app_id = _safe_int(item.get("appid"), 0)
        return app_id

    def _extract_store_cover_url(self, item: Dict[str, Any]) -> str:
        for key in (
            "large_capsule_image",
            "header_image",
            "capsule_image",
            "small_capsule_image",
            "tiny_image",
        ):
            value = str(item.get(key, "") or "").strip()
            if value.startswith("http://") or value.startswith("https://"):
                return value

        app_id = self._extract_store_app_id(item)
        if app_id > 0:
            return f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/capsule_616x353.jpg"
        return ""

    def get_cover_proxy_base(self) -> str:
        """返回封面代理 URL 前缀；本地服务未运行时返回空。"""
        if not bool(getattr(self.plugin, "server_running", False)):
            return ""
        port = int(getattr(self.plugin, "server_port", 0) or 0)
        if port <= 0:
            return ""
        return f"http://127.0.0.1:{port}/api/tianyi/cover-image"

    async def fetch_cover_image(self, url: str, *, max_bytes: int = 8 * 1024 * 1024) -> Tuple[bytes, str]:
        """拉取并磁盘缓存封面图（仅允许 Steam/封面 CDN 域名）。"""
        raw = str(url or "").strip()
        if not raw or len(raw) > 2048:
            raise ValueError("封面 URL 无效")
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("封面 URL 协议不支持")
        host = str(parsed.hostname or "").strip().lower().rstrip(".")
        allowed_suffixes = (
            "steamstatic.com",
            "steamcdn-a.akamaihd.net",
            "akamaihd.net",
            "steamgriddb.com",
            "steamusercontent.com",
        )
        if not any(host == suffix or host.endswith("." + suffix) for suffix in allowed_suffixes):
            raise ValueError("封面域名不允许")
        state_dir = os.path.dirname(self.store.state_file)
        cache_dir = os.path.join(state_dir, "cover_cache")
        os.makedirs(cache_dir, exist_ok=True)
        digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        cached_path = ""
        cached_type = ""
        for ext, content_type in ((".jpg", "image/jpeg"), (".png", "image/png"), (".webp", "image/webp"), (".gif", "image/gif")):
            candidate = os.path.join(cache_dir, digest + ext)
            if os.path.isfile(candidate):
                try:
                    if time.time() - os.path.getmtime(candidate) < 30 * 86400:
                        cached_path, cached_type = candidate, content_type
                        break
                except OSError:
                    pass
        if cached_path:
            try:
                with open(cached_path, "rb") as fh:
                    return fh.read(), cached_type
            except OSError:
                pass
        timeout = aiohttp.ClientTimeout(total=20, connect=10)
        connector = aiohttp.TCPConnector(ssl=build_tls_context())
        async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
            async with session.get(raw, headers={"User-Agent": "freedeckCY/cover-proxy"}, allow_redirects=False) as response:
                if response.status >= 400:
                    raise RuntimeError(f"封面下载失败 HTTP {response.status}")
                content_type = str(response.headers.get("Content-Type", "") or "").split(";", 1)[0].strip().lower()
                if not content_type.startswith("image/"):
                    raise RuntimeError("服务器返回的不是图片")
                data = bytearray()
                async for chunk in response.content.iter_chunked(64 * 1024):
                    data.extend(chunk)
                    if len(data) > max_bytes:
                        raise RuntimeError("封面图片超过大小限制")
        ext = { "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif" }.get(content_type, ".jpg")
        temp_path = os.path.join(cache_dir, digest + ext + ".tmp")
        final_path = os.path.join(cache_dir, digest + ext)
        try:
            with open(temp_path, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(temp_path, final_path)
        except Exception:
            try:
                os.unlink(temp_path)
            except OSError:
                pass
        return bytes(data), content_type

    def _build_store_square_cover_url(self, app_id: int) -> str:
        """优先返回更适合方形裁切的 Steam 竖版素材 URL。"""
        if _safe_int(app_id, 0) <= 0:
            return ""
        app = _safe_int(app_id, 0)
        return f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app}/library_600x900.jpg"

    async def _fetch_protondb_summary(self, *, session: aiohttp.ClientSession, app_id: int) -> Dict[str, Any]:
        """读取 ProtonDB 摘要信息。"""
        if app_id <= 0:
            return {}
        api_url = f"https://www.protondb.com/api/v1/reports/summaries/{int(app_id)}.json"
        headers = {
            "Accept": "application/json, text/plain, */*",
            "User-Agent": "Mozilla/5.0 (freedeckCY/1.0; +https://cloud.189.cn)",
            "Referer": "https://www.protondb.com/",
        }
        try:
            timeout = aiohttp.ClientTimeout(total=PROTONDB_HTTP_TIMEOUT_SECONDS)
            async with session.get(api_url, headers=headers, timeout=timeout) as resp:
                if int(resp.status) != 200:
                    return {}
                payload = await resp.json(content_type=None)
                if not isinstance(payload, dict):
                    return {}
                tier = str(payload.get("tier", "") or "").strip()
                return {"tier": tier}
        except Exception:
            return {}

    def _build_hltb_search_payload(self, term: str) -> Dict[str, Any]:
        """构建 HLTB 搜索请求体。"""
        text = str(term or "").strip()
        words = [item for item in re.split(r"\s+", text) if item]
        if not words and text:
            words = [text]
        return {
            "searchType": "games",
            "searchTerms": words[:8],
            "searchPage": 1,
            "size": 20,
            "searchOptions": {
                "games": {
                    "userId": 0,
                    "platform": "",
                    "sortCategory": "popular",
                    "rangeCategory": "main",
                    "rangeTime": {"min": 0, "max": 0},
                    "gameplay": {
                        "perspective": "",
                        "flow": "",
                        "genre": "",
                        "difficulty": "",
                    },
                    "rangeYear": {"min": "", "max": ""},
                    "modifier": "hide_dlc",
                },
                "users": {"sortCategory": "postcount"},
                "lists": {"sortCategory": "follows"},
                "filter": "",
                "sort": 0,
                "randomizer": 0,
            },
            "useCache": True,
        }

    async def _fetch_hltb_token(self, *, session: aiohttp.ClientSession, headers: Dict[str, str]) -> str:
        """获取 HLTB finder API 的短期鉴权 token。"""
        init_url = f"{HLTB_TOKEN_URL}?t={int(time.time() * 1000)}"
        try:
            async with session.get(init_url, headers=headers) as resp:
                if int(resp.status) != 200:
                    return ""
                data = await resp.json(content_type=None)
        except Exception:
            return ""
        if not isinstance(data, dict):
            return ""
        token = str(data.get("token", "") or "").strip()
        return token

    async def _post_hltb_search(
        self,
        *,
        session: aiohttp.ClientSession,
        payload: Dict[str, Any],
        headers: Dict[str, str],
        token: str,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """请求 HLTB finder 搜索接口。"""
        req_headers = dict(headers)
        if token:
            req_headers["x-auth-token"] = token
        try:
            async with session.post(HLTB_SEARCH_URL, headers=req_headers, json=payload) as resp:
                status = int(resp.status)
                if status != 200:
                    return status, []
                data = await resp.json(content_type=None)
        except Exception:
            return 0, []
        rows = data.get("data") if isinstance(data, dict) else []
        if isinstance(rows, list):
            return 200, [item for item in rows if isinstance(item, dict)]
        return 200, []

    async def _post_hltb_search_legacy(
        self,
        *,
        session: aiohttp.ClientSession,
        payload: Dict[str, Any],
        headers: Dict[str, str],
    ) -> List[Dict[str, Any]]:
        """兼容旧版 HLTB /api/search 接口。"""
        try:
            async with session.post(HLTB_LEGACY_SEARCH_URL, headers=headers, json=payload) as resp:
                if int(resp.status) != 200:
                    return []
                data = await resp.json(content_type=None)
        except Exception:
            return []
        rows = data.get("data") if isinstance(data, dict) else []
        if isinstance(rows, list):
            return [item for item in rows if isinstance(item, dict)]
        return []

    def _pick_hltb_candidate(
        self,
        *,
        title: str,
        term: str,
        app_id: int,
        rows: Any,
    ) -> Optional[Dict[str, Any]]:
        """从 HLTB 搜索结果中选取最佳候选。"""
        if not isinstance(rows, list) or not rows:
            return None

        query_norm = self._normalize_cover_text(title or term)
        query_tokens = set(query_norm.split()) if query_norm else set()
        best_score = -1
        best_item: Optional[Dict[str, Any]] = None

        for item in rows[:HLTB_SEARCH_LIMIT]:
            if not isinstance(item, dict):
                continue
            game_name = str(item.get("game_name", "") or "").strip()
            if not game_name:
                continue

            candidate_app_id = _safe_int(item.get("profile_steam"), 0)
            name_norm = self._normalize_cover_text(game_name)
            name_tokens = set(name_norm.split()) if name_norm else set()

            score = 1
            if app_id > 0 and candidate_app_id == app_id:
                score += 260
            if query_norm and name_norm:
                if query_norm == name_norm:
                    score += 120
                elif query_norm in name_norm or name_norm in query_norm:
                    score += 80
            if query_tokens and name_tokens:
                score += len(query_tokens & name_tokens) * 14
            score += min(20, max(0, _safe_int(item.get("comp_all_count"), 0)) // 500)

            if score > best_score:
                best_score = score
                best_item = dict(item)

        return best_item

    async def resolve_hltb_stats(
        self,
        *,
        game_id: str = "",
        title: str = "",
        categories: str = "",
        app_id: int = 0,
        force_refresh: bool = False,
    ) -> Dict[str, Any]:
        """查询并缓存 HLTB 时长数据。"""
        cache_key = str(game_id or title or "").strip().lower()
        now_ts = _now_wall_ts()
        if not cache_key or not str(title or "").strip():
            return {
                "main_story_hours": 0.0,
                "main_story_text": "-",
                "total_hours": 0.0,
                "total_time_text": "-",
                "hltb_game_id": 0,
                "matched_title": "",
                "source_term": "",
                "cached": False,
            }

        if not force_refresh:
            async with self._hltb_lock:
                cached = self._hltb_cache.get(cache_key)
                if isinstance(cached, dict) and _safe_int(cached.get("expires_at"), 0) > now_ts:
                    main_hours = float(cached.get("main_story_hours", 0.0) or 0.0)
                    total_hours = float(cached.get("total_hours", 0.0) or 0.0)
                    return {
                        "main_story_hours": main_hours,
                        "main_story_text": _format_hours_value(main_hours),
                        "total_hours": total_hours,
                        "total_time_text": _format_hours_value(total_hours),
                        "hltb_game_id": _safe_int(cached.get("hltb_game_id"), 0),
                        "matched_title": str(cached.get("matched_title", "") or ""),
                        "source_term": str(cached.get("source_term", "") or ""),
                        "cached": True,
                    }

        main_hours = 0.0
        total_hours = 0.0
        hltb_game_id = 0
        matched_title = ""
        source_term = ""
        terms = self._build_catalog_cover_terms(title=title, categories=categories)
        if not terms:
            terms = [str(title or "").strip()]

        if terms:
            headers = {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/json",
                "Origin": "https://howlongtobeat.com",
                "Referer": "https://howlongtobeat.com/",
                "User-Agent": "Mozilla/5.0 (freedeckCY/1.0; +https://cloud.189.cn)",
            }
            try:
                timeout = aiohttp.ClientTimeout(total=HLTB_HTTP_TIMEOUT_SECONDS)
                async with aiohttp.ClientSession(timeout=timeout, connector=make_aiohttp_connector()) as session:
                    for term in terms:
                        payload = self._build_hltb_search_payload(term)
                        rows: List[Dict[str, Any]] = []

                        # 优先走 legacy 接口（参考 hltb-for-deck），成功率与速度在 Deck 端更稳定。
                        rows = await self._post_hltb_search_legacy(
                            session=session,
                            payload=payload,
                            headers=headers,
                        )

                        if not rows:
                            token = await self._fetch_hltb_token(session=session, headers=headers)
                            status, rows = await self._post_hltb_search(
                                session=session,
                                payload=payload,
                                headers=headers,
                                token=token,
                            )
                            if status in {401, 403}:
                                token = await self._fetch_hltb_token(session=session, headers=headers)
                                if token:
                                    status, rows = await self._post_hltb_search(
                                        session=session,
                                        payload=payload,
                                        headers=headers,
                                        token=token,
                                    )

                        candidate = self._pick_hltb_candidate(
                            title=title,
                            term=term,
                            app_id=app_id,
                            rows=rows,
                        )
                        if not candidate:
                            continue

                        comp_main = max(0, _safe_int(candidate.get("comp_main"), 0))
                        comp_all = max(0, _safe_int(candidate.get("comp_all"), 0))
                        comp_100 = max(0, _safe_int(candidate.get("comp_100"), 0))
                        comp_plus = max(0, _safe_int(candidate.get("comp_plus"), 0))
                        total_seconds = comp_all or comp_100 or comp_plus or comp_main
                        main_hours = round((comp_main / 3600.0), 1) if comp_main > 0 else 0.0
                        total_hours = round((total_seconds / 3600.0), 1) if total_seconds > 0 else 0.0
                        hltb_game_id = max(0, _safe_int(candidate.get("game_id"), 0))
                        matched_title = str(candidate.get("game_name", "") or "").strip()
                        source_term = str(term or "").strip()
                        break
            except Exception as exc:
                config.logger.warning("解析 HLTB 时长失败: title=%s error=%s", title, exc)

        has_positive_payload = bool(main_hours > 0 or total_hours > 0 or hltb_game_id > 0)
        expires_at = now_ts + (
            HLTB_CACHE_TTL_SECONDS if has_positive_payload else HLTB_NEGATIVE_TTL_SECONDS
        )
        cache_value = {
            "main_story_hours": float(main_hours),
            "total_hours": float(total_hours),
            "hltb_game_id": int(hltb_game_id),
            "matched_title": matched_title,
            "source_term": source_term,
            "expires_at": int(expires_at),
        }
        async with self._hltb_lock:
            self._hltb_cache[cache_key] = cache_value

        return {
            "main_story_hours": float(main_hours),
            "main_story_text": _format_hours_value(main_hours),
            "total_hours": float(total_hours),
            "total_time_text": _format_hours_value(total_hours),
            "hltb_game_id": int(hltb_game_id),
            "matched_title": matched_title,
            "source_term": source_term,
            "cached": False,
        }
