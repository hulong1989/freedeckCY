"""目录链接健康域：只读查询 Web 公共链接健康端点。

从 ``tianyi_service`` 拆出的独立 flow，供 ``TianyiService`` 继承：

- ``get_catalog_link_health(game_id)``：返回单游戏链接健康（带回退的 TTL 缓存）；
- API base 与共享社区客户端一致：``community_client.resolve_api_base(catalog_url)``
  （设置里的目录地址优先，其次内置默认目录地址）；
- 只读：不改目录 CSV、不触发下载/安装/提交；
- 任何网络/HTTP/解析失败都不抛异常，返回 ``available: false`` 的结构化结果。
"""

from __future__ import annotations

import time
from typing import Any, Dict

import catalog_health_client
import community_client


class CatalogHealthFlowMixin:
    """链接健康查询（只读，失败静默降级）。"""

    def _catalog_health_base_url(self) -> str:
        """Web API base：与社区客户端同款（设置 catalog_url > 内置默认目录地址）。"""
        settings = getattr(self.store, "settings", None)
        catalog_url = str(getattr(settings, "catalog_url", "") or "").strip()
        return community_client.resolve_api_base(catalog_url)

    def _catalog_health_client(self) -> catalog_health_client.CatalogLinkHealthClient:
        """优先使用注入的客户端（测试/替换）；否则复用进程级默认客户端。"""
        client = getattr(self, "_catalog_health_client_instance", None)
        if client is not None:
            return client
        return catalog_health_client.get_default_client()

    async def get_catalog_link_health(self, game_id: str, fresh: bool = False) -> Dict[str, Any]:
        """查询单个游戏的下载源链接健康。

        成功：``{game_id, items, available: True, fetched_at, cached: bool}``
        失败/非法 id：``{game_id, items: [], available: False, fetched_at, message}``

        永远不抛网络异常；空/非法 game_id 返回可读 message。
        """
        raw = "" if game_id is None else str(game_id)
        normalized = catalog_health_client.normalize_game_id(raw)
        if not normalized:
            text = raw.strip()
            message = "缺少游戏 ID" if not text else "游戏 ID 无效"
            return {
                "game_id": text[: catalog_health_client.MAX_GAME_ID_LENGTH],
                "items": [],
                "available": False,
                "fetched_at": int(time.time()),
                "message": message,
            }
        base_url = self._catalog_health_base_url()
        client = self._catalog_health_client()
        return await client.get_game_link_health(normalized, base_url=base_url, fresh=bool(fresh))
