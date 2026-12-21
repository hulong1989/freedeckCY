"""按需获取 Steam Deck 近七天游玩榜，只在本次插件运行期间缓存。"""

from __future__ import annotations

import asyncio
from time import monotonic

import aiohttp

import config
from tianyi_client import build_tls_context

CHART_URL = "https://api.steampowered.com/ISteamChartsService/GetMostPlayedSteamDeckGames/v1/"
# https://store.steampowered.com/charts/steamdecktopplayed 的 past week。
WEEKLY_QUERY = {"input_json": '{"top_played_period":1,"count":100}'}
REFRESH_SECONDS = 6 * 3600
RETRY_SECONDS = 5 * 60
MAX_AGE_SECONDS = 24 * 3600


def parse_weekly_ranks(payload: object) -> dict[int, int]:
    response = payload.get("response") if isinstance(payload, dict) else None
    if not isinstance(response, dict) or response.get("top_played_period") != 1:
        return {}
    rows = response.get("ranks")
    if not isinstance(rows, list):
        return {}
    ranks = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        appid, rank = row.get("appid"), row.get("rank")
        if type(appid) is int and appid > 0 and type(rank) is int and 1 <= rank <= 100:
            ranks[appid] = min(rank, ranks.get(appid, rank))
    return ranks


async def fetch_weekly_ranks() -> dict[int, int]:
    timeout = aiohttp.ClientTimeout(total=4)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(CHART_URL, params=WEEKLY_QUERY, ssl=build_tls_context()) as response:
            response.raise_for_status()
            return parse_weekly_ranks(await response.json())


class SteamDeckChart:
    def __init__(self):
        self._lock = asyncio.Lock()
        self._ranks: dict[int, int] = {}
        self._updated = 0.0
        self._next_fetch = 0.0

    async def get(self, page: int) -> tuple[dict[int, int], bool]:
        """返回排名及是否使用过期缓存。翻页沿用首屏结果，避免刷新后漏项或重复。"""
        async with self._lock:
            now = monotonic()
            # 直接跳转到非首页时，首次查询也需要拉榜。
            if now >= self._next_fetch and (page <= 1 or not self._next_fetch):
                try:
                    ranks = await fetch_weekly_ranks()
                except (aiohttp.ClientError, OSError, ValueError) as exc:
                    config.logger.warning("读取 Steam Deck 周榜失败: %s", exc)
                    ranks = {}
                if ranks:
                    self._ranks = ranks
                    self._updated = now
                self._next_fetch = now + (REFRESH_SECONDS if ranks else RETRY_SECONDS)
            age = now - self._updated
            if page <= 1 and age >= MAX_AGE_SECONDS:
                self._ranks = {}
            return self._ranks, bool(self._ranks and age >= REFRESH_SECONDS)
