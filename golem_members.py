"""Golem 群资料与成员目录。

把原先散在 ``golem_adapter.py`` 里的 ``contact/detail`` 缓存收拢到这里，并
补充 AstrBot 需要的群资料：

* ``member_table(room)``：``username -> 显示名``，供入站解析非 wxid 发送人。
* ``contact_for(room)``：兼容旧的 ``contact/detail`` 查询，返回群名和成员表。
* ``group_profile(room)``：群名、成员数、公告和成员表，供 ``get_group`` 使用。
* ``cached_profile(room)`` / ``needs_refresh(room)``：同步读取缓存、判断是否
  需要在后台刷新，供入站路径在不阻塞消息投递的前提下预热群资料。

数据来源（都是只读接口）：

* ``POST /api/contact/detail``：群名 + 成员列表（最可靠的群名来源；
  ``/api/chatroom/name/{chatroom}`` 只有 PUT，没有查询群名的 GET）。
* ``GET /api/chatroom/members/{chatroom}``：成员数与更完整的成员资料，含
  ``display_name``（群名片）和 ``nickname``（原始微信昵称）。
* ``GET /api/chatroom/info/{chatroom}``：群公告等扩展信息。

成员目录同时保留 ``display_name`` 与 ``nickname``：群聊显示名优先取群名片，
没有群名片时才退回昵称。``contact/detail`` 的成员表只有昵称，不能当成群名片。

缓存策略：成功缓存 600 秒，失败（或成员表为空）只缓存 60 秒后重试。
缓存过期后条目不会立即丢弃：读取路径（``cached_profile``）继续返回上一次
成功的资料（stale），同时 ``needs_refresh`` 允许后台刷新；刷新成功后原子
替换，刷新失败保留旧资料。失败/空结果只作为“从未成功过”时的冷启动占位，
绝不覆盖已有的成功资料。查询失败只是“没有名字”，绝不抛出异常影响消息投递。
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
class GolemMember:
    """成员目录里的一条成员资料。

    ``display_name`` 是群名片（未设置时为空），``nickname`` 是原始微信昵称。
    两者必须分开保留：入站发送者名字只优先用 ``display_name``，没有群名片时
    回退事件里原有的名字；@ 解析则允许群名片或昵称精确匹配。
    """

    username: str
    nickname: str = ""
    display_name: str = ""

    @property
    def preferred_name(self) -> str:
        """微信群里实际显示的名字：有群名片用群名片，否则用昵称。"""
        return self.display_name or self.nickname or self.username

    @property
    def mention_name(self) -> str:
        """可以在 @ 标记里使用的名字；没有可用显示名时为空。"""
        return self.display_name or self.nickname


@dataclass(frozen=True)
class GolemGroupProfile:
    """一个群的资料快照；查不到的字段保持默认空值。"""

    room_id: str
    name: str = ""
    member_count: int | None = None
    announcement: str = ""
    members: dict[str, str] = field(default_factory=dict)
    """成员 ``username -> 显示名``（群名片或昵称）。"""
    member_details: dict[str, GolemMember] = field(default_factory=dict)
    """成员 ``username -> GolemMember``，保留群名片与昵称的区别。"""

    @property
    def has_members(self) -> bool:
        return bool(self.members or self.member_details)

    def as_contact(self) -> tuple[str, dict[str, str]]:
        """兼容旧 ``_contact_for`` 的返回形状。"""
        return self.name, dict(self.members)

    def display_name_for(self, username: str) -> str:
        """成员的群名片；没有设置群名片或成员不在目录里时返回空串。"""
        member = self.member_details.get(str(username or "").strip())
        return member.display_name if member is not None else ""

    def mention_catalog(self) -> dict[str, GolemMember]:
        """@ 解析/提示词使用的成员目录。

        旧资料/测试桩只有 ``members`` 时，用显示名合成一份目录，方便 @ 按
        显示名匹配；真正的发送者群名片提升只读取 ``member_details``。
        """
        if self.member_details:
            return dict(self.member_details)
        return {
            username: GolemMember(username=username, nickname=name)
            for username, name in self.members.items()
            if username
        }


EMPTY_PROFILE = GolemGroupProfile(room_id="")


def _parse_entries(
    data: Any,
) -> tuple[int | None, list[tuple[str, str, str]]]:
    """解析成员列表，返回 (数量, [(username, nickname, display_name)])。

    新接口是 ``data.result.{count,list}``，老接口是
    ``data.{member_count,member_list}``，两种都接受。
    """
    if not isinstance(data, Mapping):
        return None, []

    count = _int_or_none(data.get("member_count"))
    entries: Any = data.get("member_list")
    result = data.get("result")
    if isinstance(result, Mapping):
        if count is None:
            count = _int_or_none(result.get("count"))
        entries = result.get("list")

    parsed: list[tuple[str, str, str]] = []
    if isinstance(entries, list):
        for entry in entries:
            if not isinstance(entry, Mapping):
                continue
            username = _text(entry.get("username"))
            if not username:
                continue
            nickname = _text(entry.get("nickname"))
            display_name = _text(entry.get("display_name"))
            parsed.append((username, nickname, display_name))
    return count, parsed


def parse_member_catalog(
    data: Any,
) -> tuple[int | None, dict[str, GolemMember]]:
    """解析成员接口，返回保留群名片/昵称区别的成员目录。"""
    count, entries = _parse_entries(data)
    members: dict[str, GolemMember] = {}
    for username, nickname, display_name in entries:
        members[username] = GolemMember(
            username=username,
            nickname=nickname,
            display_name=display_name,
        )
    return count, members


def parse_member_list(data: Any) -> tuple[int | None, dict[str, str]]:
    """解析成员接口，返回兼容旧行为的 ``username -> 显示名``。

    显示名优先群名片，其次昵称，最后回退 username。
    """
    count, entries = _parse_entries(data)
    members: dict[str, str] = {}
    for username, nickname, display_name in entries:
        members[username] = display_name or nickname or username
    return count, members


def parse_group_info(data: Any) -> tuple[str, int | None]:
    """解析 ``GET /api/chatroom/info/{chatroom}`` 的 data，返回 (公告, 状态)。"""
    if not isinstance(data, Mapping):
        return "", None
    announcement = _text(data.get("announcement"))
    status = _int_or_none(data.get("status"))
    return announcement, status


def _catalog_to_name_map(members: Mapping[str, GolemMember]) -> dict[str, str]:
    return {
        username: member.preferred_name or username
        for username, member in members.items()
    }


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

    def _lookup(self, room_id: str) -> _Entry | None:
        """读取缓存条目（包括已过期的 stale 条目），不丢弃旧数据。"""
        entry = self._entries.get(room_id)
        if entry is not None:
            self._entries.move_to_end(room_id)
        return entry

    def _fresh(self, room_id: str) -> _Entry | None:
        """只返回 TTL 内的条目；过期条目保留在缓存里继续供 stale 读取。"""
        entry = self._lookup(room_id)
        if entry is None:
            return None
        if entry.expires_at <= self._clock():
            return None
        return entry

    @staticmethod
    def _is_useful(profile: GolemGroupProfile) -> bool:
        return bool(profile.name or profile.has_members)

    @staticmethod
    def _merge_profiles(
        previous: GolemGroupProfile,
        current: GolemGroupProfile,
    ) -> GolemGroupProfile:
        """刷新不完整时合并新旧资料：新数据优先，旧资料兜底不丢。"""
        details: dict[str, GolemMember] = dict(previous.member_details)
        for username, member in current.member_details.items():
            old = details.get(username)
            details[username] = GolemMember(
                username=username,
                nickname=member.nickname or (old.nickname if old else ""),
                display_name=member.display_name or (old.display_name if old else ""),
            )
        members = dict(previous.members)
        members.update(current.members)
        if details:
            merged_names = _catalog_to_name_map(details)
            for username, name in merged_names.items():
                if name:
                    members[username] = name
        return GolemGroupProfile(
            room_id=current.room_id or previous.room_id,
            name=current.name or previous.name,
            member_count=(
                current.member_count
                if current.member_count is not None
                else previous.member_count
            ),
            announcement=current.announcement or previous.announcement,
            members=members,
            member_details=details,
        )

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

    # ----------------------------------------------------------- 同步读取缓存

    def cached_profile(self, room_id: str) -> GolemGroupProfile:
        """只读缓存（不发起网络请求、不计数）。

        没有缓存时返回空资料；条目过期后仍返回上一次成功的资料（stale），
        由 ``needs_refresh`` 触发后台刷新，避免入站路径因缓存过期认不出人。
        """
        resolved = (room_id or "").strip()
        if not resolved:
            return EMPTY_PROFILE
        entry = self._lookup(resolved)
        if entry is None:
            return GolemGroupProfile(room_id=resolved)
        return entry.profile

    def has_catalog(self, room_id: str) -> bool:
        """缓存里是否已有可用的成员目录（包括 stale 数据）。"""
        resolved = (room_id or "").strip()
        if not resolved:
            return False
        entry = self._lookup(resolved)
        return entry is not None and entry.profile.has_members

    def needs_refresh(self, room_id: str) -> bool:
        """当前群资料是否需要发起一次后台刷新。

        * 没有缓存、缓存已过期、或只有 ``contact_for`` 的旧缓存（未补齐群资料）
          → 需要；过期时缓存仍可读取，只是允许/触发后台刷新；
        * 完整资料在 TTL 内、或刚失败处于退避期 → 不需要。
        """
        resolved = (room_id or "").strip()
        if not resolved:
            return False
        entry = self._fresh(resolved)
        if entry is None:
            return True
        return not (entry.complete or entry.backoff)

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
    ) -> tuple[int | None, dict[str, GolemMember]] | None:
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
        return parse_member_catalog(data)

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

        这是旧版入站管线的兼容入口，只做一次请求，保持旧实现的成本。
        注意 contact/detail 的成员表没有群名片，群名片要走 ``group_profile``。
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
            previous = self._entries.get(room_id)
            previous_profile = (
                previous.profile
                if previous is not None and self._is_useful(previous.profile)
                else None
            )
            if fetched is None:
                if previous_profile is not None:
                    # 刷新失败保留旧资料，短 TTL 后重试，绝不用空资料覆盖。
                    self._store(
                        room_id,
                        previous_profile,
                        ttl_s=self.failure_ttl_s,
                        complete=previous.complete,
                        backoff=True,
                    )
                    return previous_profile.as_contact()
                self._store(
                    room_id,
                    GolemGroupProfile(room_id=room_id),
                    ttl_s=self.failure_ttl_s,
                    complete=False,
                    backoff=True,
                )
                return "", {}

            name, members = fetched
            profile = GolemGroupProfile(
                room_id=room_id,
                name=name,
                members=members,
                member_details={
                    username: GolemMember(
                        username=username,
                        nickname="" if name_value == username else name_value,
                    )
                    for username, name_value in members.items()
                },
            )
            if previous_profile is not None and not members:
                # 空成员表可能只是暂时失败：保留之前的成员目录，不覆盖好数据。
                profile = self._merge_profiles(previous_profile, profile)
                ttl = self.failure_ttl_s
                backoff = True
            else:
                # 空成员表可能只是暂时失败，用短 TTL 稍后重试。
                ttl = self.ttl_s if members else self.failure_ttl_s
                backoff = not members
            self._store(
                room_id,
                profile,
                ttl_s=ttl,
                complete=False,
                backoff=backoff,
            )
            return profile.name, dict(profile.members)

    async def member_table(self, room_id: str) -> dict[str, str]:
        """``username -> 显示名``；拿不到就返回空表。

        保留兼容旧调用方/测试；适配器入站路径已改用 ``cached_profile`` /
        ``group_profile``。
        """
        _, members = await self.contact_for(room_id)
        return members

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
            member_details=profile.member_details,
        )

    async def group_profile(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
        refresh: bool = False,
    ) -> GolemGroupProfile:
        """群名 / 成员数 / 公告 / 成员表（含群名片）。查询失败时返回能拿到的部分。"""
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

            previous_entry = self._entries.get(room_id)
            previous_profile = (
                previous_entry.profile
                if previous_entry is not None
                and self._is_useful(previous_entry.profile)
                else None
            )

            if contacts is None and members_data is None and info is None:
                if previous_profile is not None:
                    # 刷新失败：保留上一次成功的资料，短 TTL 后重试。
                    profile = self._with_fallback(previous_profile, fallback_name)
                    self._store(
                        room_id,
                        profile,
                        ttl_s=self.failure_ttl_s,
                        complete=previous_entry.complete,
                        backoff=True,
                    )
                    return profile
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
            member_details: dict[str, GolemMember] = {}
            if contacts is not None:
                name, members = contacts
                # contact/detail 只有昵称：先当昵称保存，不能当成群名片。
                member_details = {
                    username: GolemMember(
                        username=username,
                        nickname="" if display == username else display,
                    )
                    for username, display in members.items()
                }

            member_count: int | None = None
            if members_data is not None:
                member_count, remote_details = members_data
                # 成员接口的资料更完整，覆盖 contact/detail 里的同名项。
                members.update(_catalog_to_name_map(remote_details))
                for username, remote in remote_details.items():
                    previous = member_details.get(username)
                    member_details[username] = GolemMember(
                        username=username,
                        nickname=remote.nickname
                        or (previous.nickname if previous else ""),
                        display_name=remote.display_name
                        or (previous.display_name if previous else ""),
                    )

            announcement = ""
            if info is not None:
                announcement, _ = info

            if not name:
                name = fallback_name
            if member_count is None and members:
                member_count = len(members)

            is_chatroom = room_id.endswith("@chatroom")
            enrichment_failed = is_chatroom and (
                members_data is None or info is None
            )
            profile = GolemGroupProfile(
                room_id=room_id,
                name=name,
                member_count=member_count,
                announcement=announcement,
                members=dict(members),
                member_details=dict(member_details),
            )
            refreshed_has_members = profile.has_members
            if previous_profile is not None and (
                contacts is None
                or enrichment_failed
                or not refreshed_has_members
            ):
                # 部分接口失败/成员表为空：保留旧成员目录兜底，避免用空/仅昵称
                # 目录覆盖已有的成功资料；下一次成功刷新再原子替换。
                profile = self._merge_profiles(previous_profile, profile)
                if not profile.name:
                    profile = self._with_fallback(profile, fallback_name)
            # 任一可选接口失败、或成员表为空时，都用短 TTL 重试；
            # 避免把“暂时查不到”缓存 10 分钟。
            ttl = (
                self.ttl_s
                if refreshed_has_members and not enrichment_failed
                else self.failure_ttl_s
            )
            self._store(
                room_id,
                profile,
                ttl_s=ttl,
                complete=True,
                backoff=not profile.has_members,
            )
            return profile
