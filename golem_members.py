"""Golem 群资料与成员目录。

把原先散在 ``golem_adapter.py`` 里的 ``contact/detail`` 缓存收拢到这里，并
补充 AstrBot 需要的群资料：

* ``member_table(room)``：``username -> 显示名``，供入站解析非 wxid 发送人。
* ``group_profile(room)``：群名、成员数、公告和成员表，供 ``get_group`` 使用。

数据来源（都是只读接口）：

* ``POST /api/contact/detail``：群名 + 成员列表（最可靠的群名来源；
  ``/api/chatroom/name/{chatroom}`` 只有 PUT，没有查询群名的 GET）。
* ``GET /api/chatroom/members/{chatroom}``：成员数与更完整的成员资料。
* ``GET /api/chatroom/info/{chatroom}``：群公告等扩展信息。

缓存策略与旧实现保持一致：成功缓存 600 秒，失败（或成员表为空）只缓存
60 秒后重试。查询失败只是“没有名字”，绝不抛出异常影响消息投递。
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote

from astrbot import logger

DEFAULT_CACHE_TTL_S = 600
FAILURE_CACHE_TTL_S = 60
DEFAULT_TIMEOUT_S = 5.0
MAX_ROOMS = 500


def _text(value: Any) -> str:
    """把 Golem 的字符串包装（str / ``{"value": ...}`` / 数字）统一成 str。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, Mapping):
        for key in ("value", "display_name", "nickname", "name", "text", "content"):
            text = _text(value.get(key))
            if text:
                return text
    return ""


def _int_or_none(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return int(value)
    text = _text(value)
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


@dataclass(frozen=True)
class GolemGroupProfile:
    """一个群的资料快照；查不到的字段保持默认空值。"""

    room_id: str
    name: str = ""
    member_count: int | None = None
    announcement: str = ""
    members: dict[str, str] = field(default_factory=dict)
    """成员 ``username -> 显示名``。"""

    @property
    def has_members(self) -> bool:
        return bool(self.members)

    def as_contact(self) -> tuple[str, dict[str, str]]:
        """兼容旧 ``_contact_for`` 的返回形状。"""
        return self.name, dict(self.members)


EMPTY_PROFILE = GolemGroupProfile(room_id="")


def parse_member_list(data: Any) -> tuple[int | None, dict[str, str]]:
    """解析 ``GET /api/chatroom/members/{chatroom}`` 的 data。

    新接口是 ``data.result.{count,list}``，老接口是
    ``data.{member_count,member_list}``，两种都接受。
    """
    if not isinstance(data, Mapping):
        return None, {}

    count = _int_or_none(data.get("member_count"))
    entries: Any = data.get("member_list")
    result = data.get("result")
    if isinstance(result, Mapping):
        if count is None:
            count = _int_or_none(result.get("count"))
        entries = result.get("list")

    members: dict[str, str] = {}
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            username = _text(entry.get("username"))
            if not username:
                continue
            members[username] = (
                _text(entry.get("display_name"))
                or _text(entry.get("nickname"))
                or username
            )
    return count, members


def parse_group_info(data: Any) -> tuple[str, int | None]:
    """解析 ``GET /api/chatroom/info/{chatroom}`` 的 data，返回 (公告, 状态)。"""
    if not isinstance(data, Mapping):
        return "", None
    announcement = _text(data.get("announcement"))
    status = _int_or_none(data.get("status"))
    return announcement, status


@dataclass
class _Entry:
    profile: GolemGroupProfile
    expires_at: float
    complete: bool = False
    backoff: bool = False
    """失败或空结果：在短 TTL 内不再重试，直接返回这份（可能为空的）资料。"""


class GolemMemberDirectory:
    """按群缓存群资料与成员表；失败退避，绝不向上抛查询异常。"""

    def __init__(
        self,
        client: Any,
        *,
        ttl_s: float = DEFAULT_CACHE_TTL_S,
        failure_ttl_s: float = FAILURE_CACHE_TTL_S,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        max_rooms: int = MAX_ROOMS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.client = client
        self.ttl_s = max(0.0, float(ttl_s))
        self.failure_ttl_s = max(0.0, float(failure_ttl_s))
        self.timeout_s = max(0.1, float(timeout_s))
        self.max_rooms = max(1, int(max_rooms))
        self._clock = clock
        self._entries: OrderedDict[str, _Entry] = OrderedDict()
        self._locks: dict[str, asyncio.Lock] = {}
        self.hits = 0
        self.misses = 0
        self.failures = 0

    # ------------------------------------------------------------------ 缓存

    def _fresh(self, room_id: str) -> _Entry | None:
        entry = self._entries.get(room_id)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            self._entries.pop(room_id, None)
            return None
        self._entries.move_to_end(room_id)
        return entry

    def _store(
        self,
        room_id: str,
        profile: GolemGroupProfile,
        *,
        ttl_s: float,
        complete: bool,
        backoff: bool = False,
    ) -> None:
        self._entries[room_id] = _Entry(
            profile=profile,
            expires_at=self._clock() + max(0.0, ttl_s),
            complete=complete,
            backoff=backoff,
        )
        self._entries.move_to_end(room_id)
        while len(self._entries) > self.max_rooms:
            old_room, _ = self._entries.popitem(last=False)
            # 只清理已经不在缓存里的锁，避免无界增长。
            if old_room not in self._entries:
                self._locks.pop(old_room, None)

    def _lock_for(self, room_id: str) -> asyncio.Lock:
        lock = self._locks.get(room_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[room_id] = lock
        return lock

    def invalidate(self, room_id: str) -> None:
        self._entries.pop(room_id, None)

    def stats(self) -> dict[str, Any]:
        return {
            "rooms": len(self._entries),
            "hits": self.hits,
            "misses": self.misses,
            "failures": self.failures,
        }

    # -------------------------------------------------------------- 远程查询

    async def _fetch_contact(self, room_id: str) -> tuple[str, dict[str, str]] | None:
        try:
            contacts = await self.client.get_contact_details(
                [room_id],
                timeout=self.timeout_s,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 名字只是增强，不能影响收消息
            self.failures += 1
            logger.debug(
                "wechat_golem: contact detail lookup failed (room=%s): %s",
                room_id,
                exc,
            )
            return None

        info = contacts.get(room_id) or {}
        name = (
            _text(info.get("display_name"))
            or _text(info.get("nickname"))
            or _text(info.get("remark"))
        )
        raw_members = info.get("members")
        members: dict[str, str] = {}
        if isinstance(raw_members, Mapping):
            members = {
                str(key): str(value)
                for key, value in raw_members.items()
                if str(key).strip() and str(value).strip()
            }
        return name, members

    async def _get_json(self, path: str) -> Any:
        # 复用 GolemClient 的传输层，避免在 client 里新增/改动方法。
        request = getattr(self.client, "_request_json", None)
        if request is None:
            return None
        return await request("GET", path, timeout=self.timeout_s)

    async def _fetch_members(
        self, room_id: str
    ) -> tuple[int | None, dict[str, str]] | None:
        if not room_id.endswith("@chatroom"):
            return None
        target = quote(room_id, safe="@._-~")
        try:
            data = await self._get_json(f"/api/chatroom/members/{target}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            logger.debug(
                "wechat_golem: chatroom members lookup failed (room=%s): %s",
                room_id,
                exc,
            )
            return None
        return parse_member_list(data)

    async def _fetch_info(self, room_id: str) -> tuple[str, int | None] | None:
        if not room_id.endswith("@chatroom"):
            return None
        target = quote(room_id, safe="@._-~")
        try:
            data = await self._get_json(f"/api/chatroom/info/{target}")
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            self.failures += 1
            logger.debug(
                "wechat_golem: chatroom info lookup failed (room=%s): %s",
                room_id,
                exc,
            )
            return None
        return parse_group_info(data)

    # ------------------------------------------------------------------ 对外

    async def contact_for(self, room_id: str) -> tuple[str, dict[str, str]]:
        """一次 contact/detail 取群名和成员表；失败返回空值。

        这是入站管线的兼容入口，只做一次请求，保持旧实现的成本。
        """
        room_id = (room_id or "").strip()
        if not room_id:
            return "", {}

        cached = self._fresh(room_id)
        if cached is not None:
            self.hits += 1
            return cached.profile.as_contact()

        self.misses += 1
        async with self._lock_for(room_id):
            cached = self._fresh(room_id)
            if cached is not None:
                self.hits += 1
                return cached.profile.as_contact()

            fetched = await self._fetch_contact(room_id)
            if fetched is None:
                self._store(
                    room_id,
                    GolemGroupProfile(room_id=room_id),
                    ttl_s=self.failure_ttl_s,
                    complete=False,
                    backoff=True,
                )
                return "", {}

            name, members = fetched
            # 空成员表可能只是暂时失败，用短 TTL 稍后重试。
            ttl = self.ttl_s if members else self.failure_ttl_s
            self._store(
                room_id,
                GolemGroupProfile(room_id=room_id, name=name, members=members),
                ttl_s=ttl,
                complete=False,
                backoff=not members,
            )
            return name, dict(members)

    async def member_table(self, room_id: str) -> dict[str, str]:
        """``username -> 显示名``；拿不到就返回空表。"""
        _, members = await self.contact_for(room_id)
        return members

    def cached_member_table(self, room_id: str) -> dict[str, str]:
        """只读缓存里的成员表，不发起请求（供同步入口使用）。"""
        entry = self._fresh((room_id or "").strip())
        if entry is None:
            return {}
        return dict(entry.profile.members)

    @staticmethod
    def _with_fallback(
        profile: GolemGroupProfile, fallback_name: str
    ) -> GolemGroupProfile:
        if profile.name or not fallback_name:
            return profile
        return GolemGroupProfile(
            room_id=profile.room_id,
            name=fallback_name,
            member_count=profile.member_count,
            announcement=profile.announcement,
            members=profile.members,
        )

    async def group_profile(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
        refresh: bool = False,
    ) -> GolemGroupProfile:
        """群名 / 成员数 / 公告 / 成员表。查询失败时返回能拿到的部分。"""
        room_id = (room_id or "").strip()
        if not room_id:
            return EMPTY_PROFILE

        if not refresh:
            cached = self._fresh(room_id)
            # complete：完整资料；backoff：刚失败过，短 TTL 内不再打 Core。
            if cached is not None and (cached.complete or cached.backoff):
                self.hits += 1
                return self._with_fallback(cached.profile, fallback_name)

        self.misses += 1
        async with self._lock_for(room_id):
            if not refresh:
                cached = self._fresh(room_id)
                if cached is not None and (cached.complete or cached.backoff):
                    self.hits += 1
                    return self._with_fallback(cached.profile, fallback_name)

            contacts = await self._fetch_contact(room_id)
            members_data = await self._fetch_members(room_id)
            info = await self._fetch_info(room_id)

            if contacts is None and members_data is None and info is None:
                profile = GolemGroupProfile(room_id=room_id, name=fallback_name)
                self._store(
                    room_id,
                    profile,
                    ttl_s=self.failure_ttl_s,
                    complete=False,
                    backoff=True,
                )
                return profile

            name = ""
            members: dict[str, str] = {}
            if contacts is not None:
                name, members = contacts

            member_count: int | None = None
            if members_data is not None:
                member_count, remote_members = members_data
                # 成员接口的资料更完整，覆盖 contact/detail 里的同名项。
                members.update(remote_members)

            announcement = ""
            if info is not None:
                announcement, _ = info

            if not name:
                name = fallback_name
            if member_count is None and members:
                member_count = len(members)

            profile = GolemGroupProfile(
                room_id=room_id,
                name=name,
                member_count=member_count,
                announcement=announcement,
                members=dict(members),
            )
            # 任一可选接口失败、或成员表为空时，都用短 TTL 重试；
            # 避免把“暂时查不到”缓存 10 分钟。
            is_chatroom = room_id.endswith("@chatroom")
            enrichment_failed = is_chatroom and (
                members_data is None or info is None
            )
            ttl = (
                self.ttl_s
                if members and not enrichment_failed
                else self.failure_ttl_s
            )
            self._store(
                room_id,
                profile,
                ttl_s=ttl,
                complete=True,
                backoff=not members,
            )
            return profile
