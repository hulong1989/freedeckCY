"""Community 域：共享社区评论/点赞/离线队列业务编排。

从 tianyi_service.TianyiService 拆出的社区域（P0 渐进拆分 1D）：
- 社区服务地址 / 设备 ID 上下文与昵称、作者归一化；
- server / local 同形 payload 归一化（评论字段形状固定）；
- 评论、点赞/点踩、举报、删除的远端优先 + 本机回退；
- 本机离线队列 flush、待同步计数与已同步标记。

只依赖 self.plugin / self.store 与 game_community、community_client、
tianyi_store 等叶子模块；不反向 import tianyi_service。
"""

from __future__ import annotations

import asyncio
import os
from typing import Any, Dict, List, Optional, Tuple

import community_client
import config
from game_community import add_comment as _community_add_comment
from game_community import delete_comment as _community_delete_comment
from game_community import get_device_id as _community_get_device_id
from game_community import get_game_community as _community_get_game
from game_community import get_pending_count as _community_get_pending_count
from game_community import list_pending as _community_list_pending
from game_community import mark_comment_synced as _community_mark_comment_synced
from game_community import mark_reaction_synced as _community_mark_reaction_synced
from game_community import react_game as _community_react_game
from game_community import remove_pending as _community_remove_pending
from service_common import _is_within_dir
from tianyi_store import clean_community_nickname

# 共享社区：403 封禁统一提示文案（main 层据此返回 banned 标记）。
COMMUNITY_BANNED_MESSAGE = "该设备已被限制发言"


class CommunityFlowMixin:
    """Community 域：共享社区评论/点赞/离线队列。"""

    def _community_store_path(self) -> str:
        return os.path.join(config.DECKY_SEND_DIR, "community.json")

    def _community_base_url(self) -> str:
        """共享社区 API base（设置 catalog_url > 内置默认目录地址）。"""
        settings = getattr(self.store, "settings", None)
        catalog_url = str(getattr(settings, "catalog_url", "") or "").strip()
        return community_client.resolve_api_base(catalog_url)

    def _community_nickname(self) -> str:
        """当前社区昵称（空串=匿名）。"""
        settings = getattr(self.store, "settings", None)
        return clean_community_nickname(getattr(settings, "community_nickname", ""))

    def _community_author(self, author: Optional[str] = None) -> str:
        """评论作者：设置昵称优先；昵称为空时保留显式 author，否则匿名玩家。"""
        nickname = self._community_nickname()
        if nickname:
            return nickname
        explicit = clean_community_nickname(author)
        if explicit and explicit != "我":
            return explicit
        return "匿名玩家"

    async def _community_request_context(self) -> Optional[Tuple[str, str]]:
        """返回 (base_url, device_id)；未配置 base 或设备 ID 不可用时返回 None。"""
        base = self._community_base_url()
        if not base:
            return None
        try:
            device_id = await asyncio.to_thread(_community_get_device_id, self._community_store_path())
        except Exception as exc:
            config.logger.warning("读取社区设备 ID 失败: %s", exc)
            return None
        if not device_id:
            return None
        return base, device_id

    @staticmethod
    def _community_safe_int(value: Any, default: int = 0) -> int:
        try:
            return max(0, int(value))
        except Exception:
            return default

    @classmethod
    def _community_comment_view(cls, item: Any) -> Optional[Dict[str, Any]]:
        """归一化单条评论（远端与本机共用），保证前端字段形状固定。"""
        if not isinstance(item, dict):
            return None
        text = str(item.get("text") or "").strip()
        if not text:
            return None
        try:
            created_at = max(0, int(item.get("created_at") or 0))
        except Exception:
            created_at = 0
        return {
            "id": str(item.get("id") or ""),
            "author": str(item.get("author") or "匿名玩家"),
            "text": text,
            "created_at": created_at,
            "mine": bool(item.get("mine", False)),
            "likes": cls._community_safe_int(item.get("likes")),
            "liked": bool(item.get("liked", False)),
            "pending": bool(item.get("pending", False)),
        }

    @classmethod
    def _community_payload_view(
        cls,
        payload: Dict[str, Any],
        *,
        source: str,
        offline: bool,
        banned: bool = False,
        pending_count: Optional[int] = None,
    ) -> Dict[str, Any]:
        """统一社区 payload：server/local 同形；comments 缺省字段补 0/false。"""
        data = dict(payload or {})
        comments: List[Dict[str, Any]] = []
        for item in list(data.get("comments") or []):
            view = cls._community_comment_view(item)
            if view is not None:
                comments.append(view)
        data["comments"] = comments
        data["likes"] = cls._community_safe_int(data.get("likes"))
        data["dislikes"] = cls._community_safe_int(data.get("dislikes"))
        data["my_reaction"] = str(data.get("my_reaction") or "")
        total = cls._community_safe_int(data.get("total_comments"))
        data["total_comments"] = max(total, len(comments))
        data["banned"] = bool(banned or data.get("banned", False))
        data["source"] = str(source)
        data["offline"] = bool(offline)
        if pending_count is not None:
            data["pending_count"] = max(0, int(pending_count))
        return data

    @classmethod
    def _community_server_payload(cls, payload: Dict[str, Any]) -> Dict[str, Any]:
        return cls._community_payload_view(payload, source="server", offline=False)

    @classmethod
    def _community_local_payload(
        cls,
        payload: Dict[str, Any],
        *,
        pending_count: int = 0,
        banned: bool = False,
    ) -> Dict[str, Any]:
        return cls._community_payload_view(
            payload,
            source="local",
            offline=True,
            banned=banned,
            pending_count=pending_count,
        )

    async def _community_pending_count(self) -> int:
        try:
            return await asyncio.to_thread(_community_get_pending_count, self._community_store_path())
        except Exception as exc:
            config.logger.warning("读取社区离线队列失败: %s", exc)
            return 0

    async def _community_remove_pending_entry(self, pending_id: str) -> bool:
        if not pending_id:
            return False
        try:
            return bool(await asyncio.to_thread(
                _community_remove_pending,
                self._community_store_path(),
                pending_id,
            ))
        except Exception as exc:
            config.logger.warning("清理社区离线队列失败: %s", exc)
            return False

    async def _flush_community_pending(
        self,
        game_id: str,
        base: str,
        device_id: str,
    ) -> Optional[Dict[str, Any]]:
        """尽力把该游戏的离线队列同步到远端。

        成功一条移除一条；403 返回 ``{"banned": True, ...}`` 让调用方停止并提示；
        网络失败返回 None，剩余队列保留到下次重试。
        """
        path = self._community_store_path()
        try:
            entries = await asyncio.to_thread(_community_list_pending, path, game_id)
        except Exception as exc:
            config.logger.warning("读取社区离线队列失败: %s", exc)
            return None
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            pending_id = str(entry.get("id") or "")
            entry_type = str(entry.get("type") or "")
            try:
                if entry_type == "comment":
                    remote = await community_client.add_game_comment(
                        str(entry.get("game_id") or ""),
                        device_id,
                        str(entry.get("author") or "匿名玩家"),
                        str(entry.get("text") or ""),
                        base_url=base,
                    )
                elif entry_type == "reaction":
                    remote = await community_client.react_game_community(
                        str(entry.get("game_id") or ""),
                        device_id,
                        str(entry.get("reaction") or "none"),
                        base_url=base,
                    )
                else:
                    continue
            except asyncio.CancelledError:
                raise
            except community_client.CommunityBannedError as exc:
                return {"banned": True, "message": str(exc) or COMMUNITY_BANNED_MESSAGE}
            except Exception as exc:
                config.logger.warning("同步社区离线队列失败，保留待下次重试: %s", exc)
                return None
            if not isinstance(remote, dict):
                # 网络/404/非法响应：保留剩余队列，避免丢评论。
                return None
            try:
                # 远端已成功：把对应本机评论/反应标记为已同步，再移除队列项。
                if entry_type == "comment":
                    await asyncio.to_thread(_community_mark_comment_synced, path, pending_id, "")
                elif entry_type == "reaction":
                    await asyncio.to_thread(
                        _community_mark_reaction_synced,
                        path,
                        str(entry.get("game_id") or game_id),
                    )
            except Exception as exc:
                config.logger.warning("更新社区本地同步标记失败: %s", exc)
            await self._community_remove_pending_entry(pending_id)
        return None

    async def _community_local_result(
        self,
        game_id: str,
        *,
        banned: bool = False,
    ) -> Dict[str, Any]:
        path = self._community_store_path()
        local = await asyncio.to_thread(_community_get_game, path, game_id)
        pending_count = await self._community_pending_count()
        return self._community_local_payload(local, pending_count=pending_count, banned=banned)

    async def get_game_community(self, game_id: str, sort: str = "latest") -> Dict[str, Any]:
        """读取共享评论/点赞状态；服务端不可用时回退本机数据。

        优先把本机离线队列 flush 到服务端；随后拉取远端（带 sort）。
        任何网络失败都回退本机，并附带 pending_count 让前端提示待同步数量。
        """
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        sort_key = community_client.normalize_sort(sort)
        context = await self._community_request_context()
        if context is not None:
            base, device_id = context
            try:
                flush_result = await self._flush_community_pending(target, base, device_id)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                config.logger.warning("同步社区离线队列失败: %s", exc)
                flush_result = None
            if isinstance(flush_result, dict) and bool(flush_result.get("banned")):
                config.logger.warning(
                    "共享社区设备被封禁，停止离线重试: %s",
                    flush_result.get("message", ""),
                )
                return await self._community_local_result(target, banned=True)
            try:
                remote = await community_client.fetch_game_community(
                    target,
                    device_id,
                    base_url=base,
                    sort=sort_key,
                )
            except asyncio.CancelledError:
                raise
            except community_client.CommunityBannedError:
                return await self._community_local_result(target, banned=True)
            except Exception as exc:
                config.logger.warning("读取共享评论失败，回退本机: %s", exc)
                remote = None
            if isinstance(remote, dict):
                data = self._community_server_payload(remote)
                # 成功路径也带 pending_count：flush 后正常为 0，便于前端展示同步状态。
                data["pending_count"] = await self._community_pending_count()
                return data
        return await self._community_local_result(target)

    async def react_game_community(self, game_id: str, reaction: str) -> Dict[str, Any]:
        """点赞/点踩/取消；优先共享服务端，失败回退本机并进入离线队列。"""
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        target_reaction = str(reaction or "").strip().lower()
        if target_reaction not in {"like", "dislike", "none"}:
            raise ValueError("reaction must be like/dislike/none")
        context = await self._community_request_context()
        if context is not None:
            base, device_id = context
            try:
                remote = await community_client.react_game_community(
                    target,
                    device_id,
                    target_reaction,
                    base_url=base,
                )
            except asyncio.CancelledError:
                raise
            except community_client.CommunityBannedError as exc:
                raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
            except Exception as exc:
                config.logger.warning("共享社区点赞失败，回退本机: %s", exc)
                remote = None
            if isinstance(remote, dict):
                return self._community_server_payload(remote)
        path = self._community_store_path()
        local = await asyncio.to_thread(
            _community_react_game,
            path,
            target,
            target_reaction,
            True,
        )
        pending_count = await self._community_pending_count()
        return self._community_local_payload(local, pending_count=pending_count)

    async def add_game_comment(self, game_id: str, text: str, author: Optional[str] = None) -> Dict[str, Any]:
        """新增评论；优先共享服务端，失败写入本机并进入离线队列。

        作者以设置里的社区昵称为准；昵称为空时保留显式 author。
        """
        target = str(game_id or "").strip()
        if not target:
            raise ValueError("game_id is empty")
        author_text = self._community_author(author)
        context = await self._community_request_context()
        if context is not None:
            base, device_id = context
            try:
                remote = await community_client.add_game_comment(
                    target,
                    device_id,
                    author_text,
                    text,
                    base_url=base,
                )
            except asyncio.CancelledError:
                raise
            except community_client.CommunityBannedError as exc:
                raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
            except Exception as exc:
                config.logger.warning("共享社区评论失败，回退本机: %s", exc)
                remote = None
            if isinstance(remote, dict):
                return self._community_server_payload(remote)
        path = self._community_store_path()
        local = await asyncio.to_thread(
            _community_add_comment,
            path,
            target,
            text,
            author_text,
            True,
        )
        pending_count = await self._community_pending_count()
        return self._community_local_payload(local, pending_count=pending_count)

    async def like_game_comment(self, game_id: str, comment_id: str) -> Dict[str, Any]:
        """点赞/取消点赞共享评论（仅远端；失败抛 ValueError，不写本机不入队）。"""
        target = str(game_id or "").strip()
        target_comment = str(comment_id or "").strip()
        if not target or not target_comment:
            raise ValueError("game_id/comment_id is empty")
        context = await self._community_request_context()
        if context is None:
            raise ValueError("网络不可用，请稍后重试")
        base, device_id = context
        try:
            remote = await community_client.like_game_comment(
                target_comment,
                device_id,
                base_url=base,
            )
        except asyncio.CancelledError:
            raise
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("共享社区评论点赞失败: %s", exc)
            remote = None
        if not isinstance(remote, dict):
            raise ValueError("网络不可用，请稍后重试")
        return {
            "game_id": target,
            "comment_id": str(remote.get("comment_id") or target_comment),
            "likes": self._community_safe_int(remote.get("likes")),
            "liked": bool(remote.get("liked", False)),
            "source": "server",
            "offline": False,
        }

    async def report_game_comment(self, comment_id: str, reason: str = "用户举报") -> Dict[str, Any]:
        """举报共享评论（仅远端；失败抛 ValueError，不写本机不入队）。"""
        target_comment = str(comment_id or "").strip()
        if not target_comment:
            raise ValueError("comment_id is empty")
        clean_reason = " ".join(str(reason or "").split())[:200] or "用户举报"
        context = await self._community_request_context()
        if context is None:
            raise ValueError("网络不可用，请稍后重试")
        base, device_id = context
        try:
            remote = await community_client.report_game_comment(
                target_comment,
                device_id,
                clean_reason,
                base_url=base,
            )
        except asyncio.CancelledError:
            raise
        except community_client.CommunityBannedError as exc:
            raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
        except Exception as exc:
            config.logger.warning("共享社区评论举报失败: %s", exc)
            remote = None
        if not isinstance(remote, dict):
            raise ValueError("举报失败，请稍后重试")
        return {
            "comment_id": target_comment,
            "reported": True,
            "message": str(remote.get("message") or "举报成功"),
            "duplicate": bool(remote.get("duplicate", False)),
            "source": "server",
            "offline": False,
        }

    async def delete_game_comment(self, game_id: str, comment_id: str) -> Dict[str, Any]:
        """删除评论；优先共享服务端，失败回退本机。

        本机 pending 评论删除时 game_community.delete_comment 会同步清掉离线队列项，
        避免远端恢复后把已删除评论补发上去。
        """
        target = str(game_id or "").strip()
        target_comment = str(comment_id or "").strip()
        if not target or not target_comment:
            raise ValueError("game_id/comment_id is empty")
        context = await self._community_request_context()
        if context is not None:
            base, device_id = context
            try:
                remote = await community_client.delete_game_comment(
                    target_comment,
                    device_id,
                    base_url=base,
                )
            except asyncio.CancelledError:
                raise
            except community_client.CommunityBannedError as exc:
                raise ValueError(str(exc) or COMMUNITY_BANNED_MESSAGE) from exc
            except Exception as exc:
                config.logger.warning("共享社区删除评论失败，回退本机: %s", exc)
                remote = None
            if isinstance(remote, dict):
                return self._community_server_payload(remote)
        path = self._community_store_path()
        local = await asyncio.to_thread(_community_delete_comment, path, target, target_comment)
        pending_count = await self._community_pending_count()
        return self._community_local_payload(local, pending_count=pending_count)

