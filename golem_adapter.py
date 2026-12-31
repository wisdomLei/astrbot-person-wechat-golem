"""AstrBot 平台适配器：微信（Golem）。

能力：SSE 订阅、私聊/群聊文本与富媒体入站、文本/图片/语音/视频/文件/引用
出站、群资料与成员缓存、入站/出站撤回、拍一拍、输入状态、按会话主动发送。
合并转发记录（type=19）会展开成可读文本；朋友圈、支付留给后续版本。
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from dataclasses import replace
from typing import Any

from astrbot import logger
from astrbot.api.event import MessageChain
from astrbot.api.message_components import Plain
from astrbot.api.platform import (
    Group,
    MessageMember,
    MessageType,
    Platform,
    PlatformMetadata,
    register_platform_adapter,
)
from astrbot.core.platform.astr_message_event import MessageSesion

from .golem_client import (
    DEFAULT_BASE_URL,
    GolemClient,
    GolemOutcomeUnknownError,
    GolemReceipt,
)
from .golem_event import GolemMessageEvent
from .golem_host import (
    DEFAULT_GROUP_INFO_CACHE_TTL_S,
    DEFAULT_GROUP_PROFILE_CACHE_TTL_S,
    GolemHostActions,
    GolemRevokeUnsupportedError,
    build_recall_message,
    parse_revoke_notice,
    resolve_host_config,
)
from .golem_inbound_media import (
    DEFAULT_CACHE_MAX_BYTES,
    DEFAULT_CACHE_TTL_S,
    MEDIA_MESSAGE_TYPES,
    InboundMediaService,
    build_rich_message,
    mention_components,
    placeholder_for_type,
)
from .golem_mapper import (
    TEXT_MESSAGE_TYPE,
    build_astrbot_message,
    inbound_room_hint,
    parse_inbound,
    unwrap_string,
)
from .golem_members import (
    EMPTY_PROFILE,
    GolemGroupProfile,
    GolemMember,
    GolemMemberDirectory,
)
from .golem_mention import rewrite_chain_mentions
from .golem_outbound_media import plan_outbound, send_outbound_plan

# 区分「调用方未提供已解析入站结果」与「已解析结果为 None（非消息）」的哨兵。
_INBOUND_UNSET = object()

DEFAULT_GROUP_CACHE_TTL_S = DEFAULT_GROUP_INFO_CACHE_TTL_S
MAX_RECEIPTS = 2_000
MAX_INBOUND_REFS = 1_000

DEFAULT_STARTUP_PROBE_GRACE_S = 15.0
ACCOUNT_PROBE_INTERVAL_S = 60.0
"""启动阶段自消息探测的宽限时间：超过后即使还没拿到自身 wxid 也放行缓存消息。"""

COLD_PROFILE_WAIT_TIMEOUT_S = 2.0
"""冷启动（缓存里完全没有该群成员目录）时等待一次群资料的最长秒数。

只有冷启动/首次见群才短暂等待；已有 stale 缓存时绝不阻塞入站消息投递。"""

MAX_STARTUP_BUFFER = 500
"""启动窗口内最多缓存的入站消息条数；超过时提前放行，避免积压/丢消息。"""

WECHAT_GOLEM_CONFIG_METADATA: dict[str, dict[str, Any]] = {
    "base_url": {
        "description": "Golem Core 地址",
        "type": "string",
        "hint": "Golem Core 的 HTTP 地址，默认 http://127.0.0.1:18080。",
        "show_key": True,
    },
    "token": {
        "description": "接口令牌",
        "type": "string",
        "hint": "Core 的 server.token。留空时尝试 token_file；都没有则仅适用于未设 token 的本机 Core。",
        "secret": True,
        "show_key": True,
    },
    "token_file": {
        "description": "接口令牌文件",
        "type": "string",
        "hint": "token 为空时从这里读取（只读第一行），适合 relaybot 生成的 core-token.txt。",
        "show_key": True,
    },
    "group_info_cache_ttl_s": {
        "description": "群名缓存秒数",
        "type": "int",
        "hint": "缓存入站消息里出现的群名称，供 get_group 兜底使用。0 表示不缓存。",
        "default": DEFAULT_GROUP_CACHE_TTL_S,
        "slider": {"min": 0, "max": 3600, "step": 30},
    },
    "group_profile_cache_ttl_s": {
        "description": "群资料缓存秒数",
        "type": "int",
        "hint": "群名/成员数/公告/成员表的缓存时间；查询失败固定 60 秒后重试。0 表示每次都重新查。",
        "default": DEFAULT_GROUP_PROFILE_CACHE_TTL_S,
        "slider": {"min": 0, "max": 3600, "step": 60},
    },
    "download_images": {
        "description": "是否下载入站图片",
        "type": "bool",
        "hint": "关闭后图片和表情只保留 [图片]/[表情] 占位文本，不产生 Image 组件，也不请求 CDN。",
        "default": True,
    },
    "download_voice": {
        "description": "是否下载入站语音",
        "type": "bool",
        "hint": "关闭后不产生 Record 语音气泡；若 transcribe_voice 仍开启，仍会调用 Core 转写接口取文字。",
        "default": True,
    },
    "download_video": {
        "description": "是否下载入站视频",
        "type": "bool",
        "hint": "关闭后视频只保留 [视频] 占位文本，不产生 Video 组件，也不请求 CDN。",
        "default": True,
    },
    "download_files": {
        "description": "是否下载入站文件",
        "type": "bool",
        "hint": "关闭后 appmsg 文件不下载，只保留 [文件] 名称 文本。",
        "default": True,
    },
    "transcribe_voice": {
        "description": "入站语音自动转文字",
        "type": "bool",
        "hint": "收到语音时调用 Core 的语音转写接口，把文字追加到消息链；失败仍保留 [语音] 占位。宿主也配置了 STT 时建议只开一边。",
        "default": True,
    },
    "forward_record_render": {
        "description": "展开合并转发的聊天记录",
        "type": "bool",
        "hint": "开启后把 appmsg type=19 的 recorditem 渲染成逐行文本（发送者/时间/正文）附加到消息链；关闭时只保留 [聊天记录] 标题。",
        "default": True,
    },
    "forward_record_max_items": {
        "description": "合并转发最多展开条数",
        "type": "int",
        "hint": "超过该条数的聊天记录只显示前 N 条并标注省略数量；单条正文字符也会截断。",
        "default": 50,
        "slider": {"min": 1, "max": 200, "step": 1},
    },
    "forward_record_max_images": {
        "description": "合并转发最多下载图片数",
        "type": "int",
        "hint": "按记录顺序最多下载几张图片并附给模型；超出的图片和下载失败只保留 [图片] 占位。0 表示关闭。",
        "default": 6,
        "slider": {"min": 0, "max": 20, "step": 1},
    },
    "media_cache_mb": {
        "description": "入站媒体缓存上限（MB）",
        "type": "int",
        "hint": "图片/语音/视频/文件下载到 plugin_data 后占用超过该值时，按最旧文件清理。",
        "default": DEFAULT_CACHE_MAX_BYTES // (1024 * 1024),
        "slider": {"min": 64, "max": 10240, "step": 128},
    },
    "media_cache_ttl_h": {
        "description": "入站媒体保留时长（小时）",
        "type": "int",
        "hint": "超过该时长的下载文件会被清理；0 表示只按大小清理。",
        "default": DEFAULT_CACHE_TTL_S // 3600,
        "slider": {"min": 0, "max": 720, "step": 1},
    },
}

WECHAT_GOLEM_DEFAULT_CONFIG: dict[str, Any] = {
    "base_url": DEFAULT_BASE_URL,
    "token": "",
    "token_file": "",
    "group_info_cache_ttl_s": DEFAULT_GROUP_CACHE_TTL_S,
    "group_profile_cache_ttl_s": DEFAULT_GROUP_PROFILE_CACHE_TTL_S,
    "download_images": True,
    "download_voice": True,
    "download_video": True,
    "download_files": True,
    "transcribe_voice": True,
    "forward_record_render": True,
    "forward_record_max_items": 50,
    "forward_record_max_images": 6,
    "media_cache_mb": DEFAULT_CACHE_MAX_BYTES // (1024 * 1024),
    "media_cache_ttl_h": DEFAULT_CACHE_TTL_S // 3600,
}


def _clip(value: Any, limit: int) -> str:
    text = str(value)
    return text if len(text) <= limit else text[:limit] + "…"


def _raw_shape(raw: dict[str, Any]) -> dict[str, str]:
    """给首次原报文日志用的字段全貌；正文/source 截断，不含任何令牌。"""
    shape: dict[str, str] = {}
    for key, value in raw.items():
        if key == "content":
            shape[key] = _clip(unwrap_string(value), 200)
        elif key == "source":
            shape[key] = _clip(value, 300)
        else:
            shape[key] = _clip(value, 160)
    return shape


@register_platform_adapter(
    "wechat_golem",
    "微信（Golem）",
    default_config_tmpl=WECHAT_GOLEM_DEFAULT_CONFIG,
    adapter_display_name="微信（Golem）",
    support_streaming_message=False,
    config_metadata=WECHAT_GOLEM_CONFIG_METADATA,
)
class GolemPlatformAdapter(Platform):
    def __init__(
        self,
        platform_config: dict,
        platform_settings: dict,
        event_queue: asyncio.Queue,
    ) -> None:
        super().__init__(platform_config, event_queue)
        self.settings = platform_settings
        self.host_config = resolve_host_config(platform_config)
        self.base_url = self.host_config.base_url
        self.token = self.host_config.token
        self.token_file = self.host_config.token_file
        self.group_cache_ttl_s = self.host_config.group_info_cache_ttl_s
        self.group_profile_cache_ttl_s = (
            self.host_config.group_profile_cache_ttl_s
        )
        self.download_images = self.host_config.download_images
        self.download_voice = self.host_config.download_voice
        self.download_video = self.host_config.download_video
        self.download_files = self.host_config.download_files
        self.transcribe_voice = bool(
            platform_config.get("transcribe_voice", True)
        )
        self.forward_record_render = self.host_config.forward_record_render
        self.forward_record_max_items = self.host_config.forward_record_max_items
        self.forward_record_max_images = self.host_config.forward_record_max_images

        self.client = GolemClient(
            adapter_id=str(platform_config.get("id") or "wechat_golem"),
            base_url=self.base_url,
            token=self.token,
            token_file=self.token_file,
        )
        self.directory = GolemMemberDirectory(
            self.client,
            ttl_s=self.group_profile_cache_ttl_s,
        )
        self.host = GolemHostActions(self.client)

        self.metadata = PlatformMetadata(
            name="wechat_golem",
            description="微信（Golem）",
            id=str(self.config.get("id", "wechat_golem")),
            adapter_display_name="微信（Golem）",
            support_streaming_message=False,
            support_proactive_message=True,
        )

        self.inbound_media = InboundMediaService(
            self.client,
            adapter_id=self.meta().id,
            cache_max_bytes=self._int_config(
                "media_cache_mb",
                DEFAULT_CACHE_MAX_BYTES // (1024 * 1024),
                16,
            )
            * 1024
            * 1024,
            cache_ttl_s=self._int_config(
                "media_cache_ttl_h",
                DEFAULT_CACHE_TTL_S // 3600,
                0,
            )
            * 3600,
        )

        self._shutdown_event = asyncio.Event()
        self._account_task: asyncio.Task | None = None
        self._self_wxid = ""
        self._receipts: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._inbound_refs: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._group_names: OrderedDict[str, tuple[str, float]] = OrderedDict()
        self._profile_tasks: dict[str, asyncio.Task] = {}
        self.cold_profile_wait_timeout_s = COLD_PROFILE_WAIT_TIMEOUT_S
        self._first_raw_logged = False
        # 启动阶段（自身 wxid 探测完成前）的自消息兜底：
        # 期间入站消息先缓存、不立即投递；探测完成后按 self_wxid / 发送回执
        # 丢弃自己的回显，其余按原顺序补投。宽限超时或缓存溢出时放行，
        # 保证不因兜底而漏掉真实消息。
        self._inbound_lock = asyncio.Lock()
        self._startup_gate_active = False
        self._probe_done = False
        self._startup_buffer: list[
            tuple[dict[str, Any], dict[str, str] | None, str, dict[str, GolemMember] | None]
        ] = []
        self._startup_watchdog: asyncio.Task | None = None
        self.startup_probe_grace_s = DEFAULT_STARTUP_PROBE_GRACE_S
        # 登录账号探测间隔：拿到 wxid 后仍低频复探，换号/重登后及时更新，
        # 否则自回声过滤会一直用旧账号。
        self.account_probe_interval_s = ACCOUNT_PROBE_INTERVAL_S

    def _int_config(self, key: str, default: int, minimum: int) -> int:
        try:
            value = int(self.config.get(key, default))
        except (TypeError, ValueError):
            value = default
        return max(minimum, value)

    # ------------------------------------------------------------ 群名缓存

    def _remember_group_name(self, group_id: str, name: str) -> None:
        if not group_id or not name or self.group_cache_ttl_s <= 0:
            return
        expires_at = time.monotonic() + self.group_cache_ttl_s
        self._group_names[group_id] = (name, expires_at)
        self._group_names.move_to_end(group_id)
        while len(self._group_names) > 500:
            self._group_names.popitem(last=False)

    def _cached_group_name(self, group_id: str) -> str:
        entry = self._group_names.get(group_id)
        if not entry:
            return ""
        name, expires_at = entry
        if expires_at < time.monotonic():
            self._group_names.pop(group_id, None)
            return ""
        return name

    # ------------------------------------------------------- 群信息/成员缓存

    def _cached_member_catalog(self, room_id: str) -> dict[str, GolemMember]:
        """同步读取群成员目录（含群名片/昵称）；不发起网络请求。"""
        room = (room_id or "").strip()
        if not room:
            return {}
        cached = getattr(self.directory, "cached_profile", None)
        if not callable(cached):
            return {}
        try:
            profile = cached(room)
        except Exception as exc:  # noqa: BLE001 - 目录只是增强
            logger.debug(
                "wechat_golem(%s): cached member catalog failed (room=%s): %s",
                self.meta().id,
                room,
                exc,
            )
            return {}
        if not isinstance(profile, GolemGroupProfile):
            return {}
        return profile.mention_catalog()

    def _needs_profile_refresh(self, room_id: str) -> bool:
        checker = getattr(self.directory, "needs_refresh", None)
        if not callable(checker):
            return True
        try:
            return bool(checker(room_id))
        except Exception:  # noqa: BLE001
            return False

    def _ensure_profile_task(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
    ) -> asyncio.Task | None:
        """确保每个群最多只有一个进行中的 group_profile 任务（single-flight）。"""
        room = (room_id or "").strip()
        if not room or not self._needs_profile_refresh(room):
            return None
        existing = self._profile_tasks.get(room)
        if existing is not None and not existing.done():
            return existing

        async def _refresh() -> GolemGroupProfile | None:
            try:
                return await self.directory.group_profile(
                    room,
                    fallback_name=fallback_name,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 预热失败不影响消息
                logger.debug(
                    "wechat_golem(%s): group profile refresh failed "
                    "(room=%s): %s",
                    self.meta().id,
                    room,
                    exc,
                )
                return None

        try:
            task = asyncio.create_task(_refresh())
        except RuntimeError:
            # 没有运行中的事件循环（例如同步单测直接调 _handle_inbound）。
            return None
        self._profile_tasks[room] = task

        def _done(finished: asyncio.Task) -> None:
            if self._profile_tasks.get(room) is finished:
                self._profile_tasks.pop(room, None)
            try:
                finished.exception()
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass

        task.add_done_callback(_done)
        return task

    def _schedule_profile_refresh(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
    ) -> None:
        """后台预热群资料/成员目录；不阻塞当前消息投递。"""
        self._ensure_profile_task(room_id, fallback_name=fallback_name)

    async def _wait_for_cold_profile(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
    ) -> bool:
        """冷启动时短超时等待一次群资料刷新；超时/失败返回 False 继续降级。

        复用 ``_profile_tasks`` 里的进行中任务做 single-flight，避免并发消息
        对同一群重复打 golem-core。超时后任务继续在后台完成，后续消息可以
        直接复用它的结果。
        """
        task = self._ensure_profile_task(room_id, fallback_name=fallback_name)
        if task is None:
            return False
        try:
            timeout = max(0.0, float(self.cold_profile_wait_timeout_s))
        except (TypeError, ValueError):
            timeout = COLD_PROFILE_WAIT_TIMEOUT_S
        if timeout <= 0:
            return False
        try:
            profile = await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except asyncio.TimeoutError:
            logger.debug(
                "wechat_golem(%s): cold profile wait timed out (room=%s, %.2fs)",
                self.meta().id,
                room_id,
                timeout,
            )
            return False
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - 预热失败/超时都走占位名降级
            return False
        return bool(
            isinstance(profile, GolemGroupProfile) and profile.has_members
        )

    async def _cancel_profile_tasks(self) -> None:
        tasks = list(self._profile_tasks.values())
        self._profile_tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    def _group_context(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
    ) -> tuple[str, dict[str, str] | None, dict[str, GolemMember] | None]:
        """取当前缓存的群名/成员表/成员目录，并按需触发后台预热。"""
        room = (room_id or "").strip()
        if not room:
            return "", None, None
        cached = getattr(self.directory, "cached_profile", None)
        profile = EMPTY_PROFILE
        if callable(cached):
            try:
                profile = cached(room)
            except Exception:  # noqa: BLE001
                profile = EMPTY_PROFILE
        if not isinstance(profile, GolemGroupProfile):
            profile = EMPTY_PROFILE
        group_name = profile.name or self._cached_group_name(room)
        members = dict(profile.members) if profile.members else None
        catalog = dict(profile.member_details) if profile.member_details else None
        self._schedule_profile_refresh(
            room,
            fallback_name=group_name or fallback_name,
        )
        return group_name, members, catalog

    async def get_group(self, group_id: str | None = None, **kwargs) -> Group | None:
        """返回群信息：群名、成员数、成员表（公告暂不放进 Group）。

        默认复用成员目录缓存（600 秒）；调用方传 ``refresh=True`` 时强制向 Core
        重新拉取群资料与成员名单（供退群检查等需要最新名单的场景使用）。
        """
        resolved = str(group_id or "").strip()
        if not resolved:
            return None

        cached_name = self._cached_group_name(resolved)
        try:
            profile = await self.directory.group_profile(
                resolved,
                fallback_name=cached_name,
                refresh=bool(kwargs.get("refresh", False)),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - 群信息只是增强
            logger.debug(
                "wechat_golem(%s): group profile lookup failed (room=%s): %s",
                self.meta().id,
                resolved,
                exc,
            )
            profile = GolemGroupProfile(room_id=resolved, name=cached_name)

        members = None
        if profile.members:
            members = [
                MessageMember(user_id=username, nickname=name or None)
                for username, name in profile.members.items()
            ]
        return Group(
            group_id=resolved,
            group_name=profile.name or cached_name or None,
            members=members,
            member_count=profile.member_count,
        )

    # ------------------------------------------------------------ 事件入口

    def meta(self) -> PlatformMetadata:
        return self.metadata

    def create_event(self, message) -> GolemMessageEvent:
        return GolemMessageEvent(
            message_str=message.message_str,
            message_obj=message,
            platform_meta=self.meta(),
            session_id=message.session_id,
            platform=self,
        )

    def _log_first_raw(self, raw: dict[str, Any]) -> None:
        if self._first_raw_logged:
            return
        self._first_raw_logged = True
        logger.debug(
            "wechat_golem(%s): first inbound raw keys=%s shape=%s",
            self.meta().id,
            sorted(raw.keys()),
            _raw_shape(raw),
        )

    def _commit_recall_notice(self, notice, *, group_name: str = "") -> None:
        """把入站撤回通知提交成事件（空消息链 + archive_event / golem_event 标记）。"""
        if notice.is_group:
            resolved_name = notice.room_name or group_name
            if resolved_name:
                self._remember_group_name(notice.room_id, resolved_name)
        message = build_recall_message(
            notice,
            self_id=self.meta().id,
            account_id=self._self_wxid,
            group_name=group_name or self._cached_group_name(notice.room_id),
        )
        logger.info(
            "wechat_golem(%s): inbound recall target=%s operator=%s",
            self.meta().id,
            notice.target_message_id,
            notice.sender_id,
        )
        if message is None:
            logger.debug(
                "wechat_golem(%s): dropped recall notice without session.",
                self.meta().id,
            )
            return
        logger.info(
            "wechat_golem(%s): inbound recall room=%s room_name=%s session=%s "
            "target=%s operator=%s text=%s",
            self.meta().id,
            notice.room_id or "-",
            notice.room_name or group_name or "-",
            message.session_id,
            notice.target_message_id,
            notice.sender_id,
            notice.text,
        )
        self.commit_event(self.create_event(message))

    def _recall_members_hint(self, raw: dict[str, Any]) -> dict[str, str] | None:
        """同步入口没拿到成员表时，读 contact/detail 缓存（不发请求）。"""
        room_id = unwrap_string(raw.get("room_id"))
        if not room_id:
            for key in ("sender", "receiver"):
                value = unwrap_string(raw.get(key))
                if "@chatroom" in value:
                    room_id = value
                    break
        if not room_id:
            return None
        getter = getattr(self.directory, "cached_profile", None)
        if not callable(getter):
            return None
        try:
            members = getattr(getter(room_id), "members", None)
        except Exception:  # noqa: BLE001 - 成员表只影响别名解析，失败按无缓存处理
            return None
        return dict(members) if members else None

    def _handle_raw(
        self,
        raw: dict[str, Any],
        *,
        members: dict[str, str] | None = None,
        group_name: str = "",
        member_catalog: dict[str, GolemMember] | None = None,
    ) -> None:
        self._log_first_raw(raw)

        # Core 没有单独的 sync::recall 事件：撤回通知是 type=10002 的普通
        # 消息，正文为 <sysmsg type="revokemsg">。必须在 parse_inbound 之前
        # 识别，否则会被当成不支持的消息类型丢掉。
        notice = parse_revoke_notice(
            raw,
            members=members or self._recall_members_hint(raw),
        )
        if notice is not None:
            self._commit_recall_notice(notice, group_name=group_name)
            return

        inbound = parse_inbound(
            raw,
            members=members,
            member_catalog=member_catalog,
        )
        if inbound is None:
            logger.debug("wechat_golem(%s): skip non-object message.", self.meta().id)
            return

        if inbound.is_group:
            resolved_group_name = inbound.room_name or group_name
            if resolved_group_name:
                self._remember_group_name(inbound.room_id, resolved_group_name)

        if self._self_wxid and inbound.sender_id == self._self_wxid:
            # 自己发出的消息会从同步流回显；不把它当成新消息处理。
            logger.debug(
                "wechat_golem(%s): skip own message new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return
        if any(
            key and key in self._receipts
            for key in (inbound.message_id, inbound.new_id, inbound.core_id)
        ):
            # 发送回执匹配 = 自己刚发出的消息回显，同样跳过。
            logger.debug(
                "wechat_golem(%s): skip own message (receipt) new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return

        self._remember_inbound_ref(inbound)

        if inbound.message_type not in (None, TEXT_MESSAGE_TYPE):
            logger.debug(
                "wechat_golem(%s): dropped unsupported inbound type=%s new_id=%s",
                self.meta().id,
                inbound.message_type,
                inbound.message_id,
            )
            return

        message = build_astrbot_message(
            inbound,
            self_id=self.meta().id,
            group_name=group_name or self._cached_group_name(inbound.room_id),
        )
        if message is None:
            logger.debug(
                "wechat_golem(%s): dropped empty inbound new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return

        logger.debug(
            "wechat_golem(%s): inbound session=%s sender=%s new_id=%s",
            self.meta().id,
            message.session_id,
            message.sender.user_id,
            message.message_id,
        )
        self.commit_event(self.create_event(message))

    async def _handle_inbound(
        self,
        raw: dict[str, Any],
        *,
        members: dict[str, str] | None = None,
        group_name: str = "",
        member_catalog: dict[str, GolemMember] | None = None,
        inbound: Any = _INBOUND_UNSET,
    ) -> None:
        """异步入站入口：串行化后交给 ``_handle_inbound_locked``。

        ``inbound`` 允许 SSE 消费循环把已经解析过的结果传进来，避免同一条
        消息重复调用 ``parse_inbound``。
        """
        async with self._inbound_lock:
            await self._handle_inbound_locked(
                raw,
                members=members,
                group_name=group_name,
                member_catalog=member_catalog,
                inbound=inbound,
            )

    def _startup_guard(self, inbound) -> str:
        """启动阶段自消息兜底的判定：``pass`` / ``drop`` / ``buffer``。

        * 探测已完成或已知自身 wxid：交给常规过滤（返回 ``pass``）；
        * 消息 id 命中本适配器发送回执：确定的自己回显，直接 ``drop``；
        * 其它情况先 ``buffer``，待探测完成后按 sender id 决定丢弃或补投。
        """
        if self._probe_done or self._self_wxid or not self._startup_gate_active:
            return "pass"
        for key in (inbound.message_id, inbound.new_id, inbound.core_id):
            if key and key in self._receipts:
                return "drop"
        return "buffer"

    async def _flush_startup_buffer(self, *, reason: str = "probe") -> None:
        """探测完成后补投启动窗口缓存的消息，丢弃自己的回显。

        在 ``_inbound_lock`` 内串行处理，保证与探测完成后的新消息保持先后
        顺序；即使探测拿不到 wxid（宽限超时），也会把缓存消息全部放行，
        宁可偶发一条自己的回显，也不漏掉真实入站消息。
        """
        async with self._inbound_lock:
            if self._probe_done:
                self._startup_gate_active = False
                return
            self._probe_done = True
            self._startup_gate_active = False
            pending = self._startup_buffer
            self._startup_buffer = []
            if pending:
                logger.info(
                    "wechat_golem(%s): flush %d buffered inbound message(s) "
                    "after startup probe (%s, self=%s)",
                    self.meta().id,
                    len(pending),
                    reason,
                    self._self_wxid or "unknown",
                )
            for raw, buffered_members, buffered_name, buffered_catalog in pending:
                try:
                    await self._handle_inbound_locked(
                        raw,
                        members=buffered_members,
                        group_name=buffered_name,
                        member_catalog=buffered_catalog,
                    )
                except Exception as exc:  # noqa: BLE001 - 单条补投失败不影响其它消息
                    logger.warning(
                        "wechat_golem(%s): flush buffered inbound failed: %s",
                        self.meta().id,
                        exc,
                    )

    async def _startup_probe_watchdog(self) -> None:
        """启动宽限计时：探测迟迟不完成时放行缓存消息，确保不漏消息。"""
        try:
            await asyncio.sleep(max(0.0, float(self.startup_probe_grace_s)))
        except asyncio.CancelledError:
            raise
        if self._probe_done:
            return
        logger.warning(
            "wechat_golem(%s): startup self probe did not resolve within %.0fs; "
            "flushing buffered inbound to avoid dropping messages.",
            self.meta().id,
            float(self.startup_probe_grace_s),
        )
        await self._flush_startup_buffer(reason="timeout")

    async def _handle_inbound_locked(
        self,
        raw: dict[str, Any],
        *,
        members: dict[str, str] | None = None,
        group_name: str = "",
        member_catalog: dict[str, GolemMember] | None = None,
        inbound: Any = _INBOUND_UNSET,
    ) -> None:
        """异步入站入口：文本保持旧行为，富媒体走下载/降级流程。"""
        self._log_first_raw(raw)

        # 撤回通知是 type=10002 的普通消息，必须先于 parse_inbound 识别，
        # 否则会被下面的“不支持类型”分支丢掉。
        notice = parse_revoke_notice(
            raw,
            members=members or self._recall_members_hint(raw),
        )
        if notice is not None:
            self._commit_recall_notice(notice, group_name=group_name)
            return

        if inbound is _INBOUND_UNSET:
            inbound = parse_inbound(
                raw,
                members=members,
                member_catalog=member_catalog,
            )
        if inbound is None:
            logger.debug("wechat_golem(%s): skip non-object message.", self.meta().id)
            return

        if inbound.is_group:
            resolved_group_name = inbound.room_name or group_name
            if resolved_group_name:
                self._remember_group_name(inbound.room_id, resolved_group_name)

        # 启动阶段自消息兜底：探测完成前先缓存，探测完成后统一决定丢弃/补投。
        guard = self._startup_guard(inbound)
        if guard == "drop":
            logger.debug(
                "wechat_golem(%s): skip own message (startup receipt echo) new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return
        if guard == "buffer":
            if len(self._startup_buffer) < MAX_STARTUP_BUFFER:
                self._startup_buffer.append(
                    (raw, members, group_name, member_catalog)
                )
                logger.debug(
                    "wechat_golem(%s): buffered inbound during startup probe "
                    "new_id=%s",
                    self.meta().id,
                    inbound.message_id,
                )
                return
            # 缓存满：提前放行，先补投已缓存消息再继续处理当前消息，避免丢消息。
            logger.warning(
                "wechat_golem(%s): startup buffer full (%d), flushing early.",
                self.meta().id,
                len(self._startup_buffer),
            )
            self._probe_done = True
            self._startup_gate_active = False
            pending = self._startup_buffer
            self._startup_buffer = []
            for item in pending:
                try:
                    await self._handle_inbound_locked(
                        item[0],
                        members=item[1],
                        group_name=item[2],
                        member_catalog=item[3],
                    )
                except Exception as exc:  # noqa: BLE001 - 单条失败不影响其它消息
                    logger.warning(
                        "wechat_golem(%s): flush buffered inbound failed: %s",
                        self.meta().id,
                        exc,
                    )

        own_by_receipt = any(
            key and key in self._receipts
            for key in (inbound.message_id, inbound.new_id, inbound.core_id)
        )
        if own_by_receipt or (
            self._self_wxid and inbound.sender_id == self._self_wxid
        ):
            logger.debug(
                "wechat_golem(%s): skip own message new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return

        self._remember_inbound_ref(inbound)

        resolved_group_name = group_name or self._cached_group_name(inbound.room_id)

        if inbound.message_type in (None, TEXT_MESSAGE_TYPE):
            message = build_astrbot_message(
                inbound,
                self_id=self.meta().id,
                group_name=resolved_group_name,
            )
            if message is None:
                logger.debug(
                    "wechat_golem(%s): dropped empty inbound new_id=%s",
                    self.meta().id,
                    inbound.message_id,
                )
                return
            mentions = mention_components(
                inbound,
                members,
                self_id=self.meta().id,
                self_wxid=self._self_wxid,
            )
            if mentions:
                message.message = [*mentions, *message.message]
        elif inbound.message_type in MEDIA_MESSAGE_TYPES:
            try:
                message = await build_rich_message(
                    inbound,
                    self_id=self.meta().id,
                    self_wxid=self._self_wxid,
                    members=members,
                    media=self.inbound_media,
                    voice_transcribe=self.transcribe_voice,
                    download_images=self.download_images,
                    download_voice=self.download_voice,
                    download_video=self.download_video,
                    download_files=self.download_files,
                    forward_record_render=self.forward_record_render,
                    forward_record_max_items=self.forward_record_max_items,
                    forward_record_max_images=self.forward_record_max_images,
                    group_name=resolved_group_name,
                )
            except Exception as exc:  # noqa: BLE001 - 解析异常也不能丢事件
                logger.exception(
                    "wechat_golem(%s): rich inbound failed, degrading to "
                    "placeholder (new_id=%s): %s",
                    self.meta().id,
                    inbound.message_id,
                    exc,
                )
                placeholder = placeholder_for_type(inbound.message_type)
                message = build_astrbot_message(
                    replace(
                        inbound,
                        message_type=TEXT_MESSAGE_TYPE,
                        content=placeholder,
                    ),
                    self_id=self.meta().id,
                    group_name=resolved_group_name,
                )
                if message is not None:
                    message.message = [
                        *mention_components(
                            inbound,
                            members,
                            self_id=self.meta().id,
                            self_wxid=self._self_wxid,
                        ),
                        Plain(placeholder),
                    ]
        else:
            logger.debug(
                "wechat_golem(%s): dropped unsupported inbound type=%s new_id=%s",
                self.meta().id,
                inbound.message_type,
                inbound.message_id,
            )
            return

        if message is None:
            logger.debug(
                "wechat_golem(%s): dropped empty inbound new_id=%s",
                self.meta().id,
                inbound.message_id,
            )
            return

        logger.debug(
            "wechat_golem(%s): inbound session=%s sender=%s new_id=%s type=%s",
            self.meta().id,
            message.session_id,
            message.sender.user_id,
            message.message_id,
            inbound.message_type,
        )
        self.commit_event(self.create_event(message))

    # ------------------------------------------------------------ 发送

    def _record_receipt(self, receipt: GolemReceipt) -> None:
        """保存 new_id -> {client_id, create_time}，供 P1 撤回使用。"""
        key = str(receipt.new_id or receipt.core_id or "")
        if not key:
            return
        self._receipts[key] = {
            "client_id": receipt.client_id,
            "create_time": receipt.create_time,
            "server_time": receipt.server_time,
        }
        self._receipts.move_to_end(key)
        while len(self._receipts) > MAX_RECEIPTS:
            self._receipts.popitem(last=False)

    @staticmethod
    def _ref_int(value: Any) -> int:
        try:
            return int(str(value).strip())
        except (TypeError, ValueError):
            return 0

    def _remember_inbound_ref(self, inbound) -> None:
        """缓存入站消息的引用元数据，供 Core 1.0.4 的引用接口构造 refer。

        golem-core 1.0.4 起 ``/api/message/quote`` 不再只收 ``refer_id``，
        而是要求完整 ``refer`` 对象（type/new_id/from_user/chat_user/
        content/create_time）。这里按入站消息记录一份，回复时按被引用消息
        的 message_id 反查即可。
        """
        # Reply.id 在不同 Core 版本/路径下可能填 svrid（new_id）或 id
        # （core_id），两个键都缓存同一份 refer，避免只命中其中一个。
        keys: list[str] = []
        for candidate in (inbound.new_id, inbound.core_id, inbound.message_id):
            key = str(candidate or "").strip()
            if key and key not in keys:
                keys.append(key)
        if not keys:
            return
        new_id = self._ref_int(inbound.new_id) or self._ref_int(inbound.core_id)
        if new_id <= 0:
            return
        # refermsg 语义与入站解析一致：from_user 为会话（群/对端），
        # chat_user 为被引用消息的发送者。
        from_user = inbound.room_id if inbound.is_group else inbound.sender_id
        chat_user = inbound.sender_id or inbound.room_id
        refer = {
            "type": int(inbound.message_type) if inbound.message_type else 1,
            "new_id": new_id,
            "from_user": from_user or "",
            "chat_user": chat_user or "",
            "content": inbound.content or "",
            "create_time": int(inbound.timestamp or 0),
        }
        for key in keys:
            self._inbound_refs[key] = refer
            self._inbound_refs.move_to_end(key)
        while len(self._inbound_refs) > MAX_INBOUND_REFS:
            self._inbound_refs.popitem(last=False)

    async def send_by_session(
        self,
        session: MessageSesion,
        message_chain: MessageChain,
    ) -> None:
        """按可持久化 session 直接发送；Golem 的 receiver 就是 session_id。

        纯文本链仍是一次 ``/api/message/text``；图片/语音/视频/文件、引用
        和群聊 @ 由 ``golem_outbound_media`` 拆分后逐段发送。全部段都失败
        时才向上抛异常，避免上层重试把已发成功的内容再发一遍。
        """
        receiver = str(session.session_id or "").strip()
        if not receiver:
            logger.warning(
                "wechat_golem(%s): send skipped, empty session_id.",
                self.meta().id,
            )
            return

        is_group = (
            session.message_type == MessageType.GROUP_MESSAGE
            or receiver.endswith("@chatroom")
        )
        chain = list(message_chain.chain)
        if is_group:
            # 兜底：其他插件/工具只传了 At(qq=...) 没带 name 时，从成员目录
            # 补上群名片/昵称；目录里没有就保持原样。
            catalog = self._cached_member_catalog(receiver)
            if catalog:
                chain, _ = rewrite_chain_mentions(chain, catalog)
        plan = plan_outbound(
            chain,
            is_group=is_group,
            self_id=self.meta().id,
            self_wxid=self._self_wxid,
            refer_lookup=lambda rid: self._inbound_refs.get(str(rid)),
        )
        if plan.unsupported:
            logger.debug(
                "wechat_golem(%s): dropped unsupported outbound components: %s",
                self.meta().id,
                ", ".join(plan.unsupported),
            )
        if plan.empty:
            logger.warning(
                "wechat_golem(%s): send skipped, no sendable content (receiver=%s).",
                self.meta().id,
                receiver,
            )
            return

        await send_outbound_plan(
            self.client,
            receiver,
            plan,
            log_prefix=f"wechat_golem({self.meta().id})",
            record_receipt=self._record_receipt,
        )
        await super().send_by_session(session, message_chain)

    async def start_typing(self, receiver: str) -> None:
        receiver = str(receiver or "").strip()
        if not receiver:
            return
        try:
            await self.client.start_typing(receiver)
        except Exception as exc:  # noqa: BLE001 - 输入状态失败不影响消息
            logger.debug(
                "wechat_golem(%s): start typing failed (receiver=%s): %s",
                self.meta().id,
                receiver,
                exc,
            )

    async def stop_typing(self, receiver: str) -> None:
        receiver = str(receiver or "").strip()
        if not receiver:
            return
        try:
            await self.client.stop_typing(receiver)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "wechat_golem(%s): stop typing failed (receiver=%s): %s",
                self.meta().id,
                receiver,
                exc,
            )

    # ------------------------------------------------------- 撤回 / 拍一拍

    async def send_pat(self, receiver: str, target: str) -> None:
        """发送拍一拍：``Poke`` 组件最终落到 ``POST /api/message/pat``。"""
        receiver = str(receiver or "").strip()
        target = str(target or "").strip()
        platform_id = str(self.meta().id or "").strip()
        if (
            platform_id
            and target
            and target.casefold() == platform_id.casefold()
        ):
            # 入站 At/Poke 可能带平台实例 ID；Core 只认 wxid。
            if self._self_wxid.strip():
                target = self._self_wxid.strip()
            else:
                logger.debug(
                    "wechat_golem(%s): skip pat for platform self_id=%s "
                    "because the login wxid is unknown.",
                    self.meta().id,
                    target,
                )
                return
        if not receiver or not target:
            logger.warning(
                "wechat_golem(%s): pat skipped, receiver=%r target=%r",
                self.meta().id,
                receiver,
                target,
            )
            return
        try:
            await self.host.pat(receiver, target)
        except GolemOutcomeUnknownError as exc:
            logger.error(
                "wechat_golem(%s): pat outcome unknown (receiver=%s target=%s): %s",
                self.meta().id,
                receiver,
                target,
                exc,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "wechat_golem(%s): pat failed (receiver=%s target=%s): %s",
                self.meta().id,
                receiver,
                target,
                exc,
            )
            raise
        logger.debug(
            "wechat_golem(%s): patted target=%s receiver=%s",
            self.meta().id,
            target,
            receiver,
        )

    async def revoke_message(self, receiver: str, message_id: str) -> None:
        """撤回自己发出的消息。

        只认本适配器自己保存的发送回执（``new_id -> client_id/create_time``），
        不给调用方任意指定回执的机会，避免撤回别人的消息。
        """
        receiver = str(receiver or "").strip()
        key = str(message_id or "").strip()
        if not receiver or not key:
            raise GolemRevokeUnsupportedError(
                "revoke needs receiver and message_id"
            )
        receipt = self._receipts.get(key) or {}
        client_id = receipt.get("client_id") or ""
        create_time = receipt.get("create_time") or receipt.get("server_time") or 0
        try:
            await self.host.revoke(
                receiver,
                key,
                client_id=client_id,
                create_time=create_time,
            )
        except GolemRevokeUnsupportedError as exc:
            logger.warning(
                "wechat_golem(%s): cannot revoke message %s (receiver=%s): %s",
                self.meta().id,
                key,
                receiver,
                exc,
            )
            raise
        except GolemOutcomeUnknownError as exc:
            logger.error(
                "wechat_golem(%s): revoke outcome unknown, NOT retrying "
                "(receiver=%s message=%s): %s",
                self.meta().id,
                receiver,
                key,
                exc,
            )
            raise
        except Exception as exc:  # noqa: BLE001
            logger.error(
                "wechat_golem(%s): revoke failed (receiver=%s message=%s): %s",
                self.meta().id,
                receiver,
                key,
                exc,
            )
            raise
        logger.debug(
            "wechat_golem(%s): revoked message=%s receiver=%s",
            self.meta().id,
            key,
            receiver,
        )

    # ------------------------------------------------------------ 生命周期

    async def _probe_account_once(self) -> None:
        """探测一次登录账号；换号/重登后更新 ``_self_wxid``。"""
        status = await self.client.get_login_status()
        username = str(status.username or "").strip()
        if not username:
            return
        if username != self._self_wxid:
            previous = self._self_wxid
            self._self_wxid = username
            logger.info(
                "wechat_golem(%s): account=%s online=%s%s",
                self.meta().id,
                username,
                status.online,
                f" (was {previous})" if previous else "",
            )
        if not self._probe_done:
            # 探测完成后补投启动窗口缓存的消息（丢弃自己的回显）。
            await self._flush_startup_buffer(reason="probe")

    async def _refresh_account_loop(self) -> None:
        """定期探测登录账号：拿一次后仍低频复探，换号/重登时刷新。"""
        while not self._shutdown_event.is_set():
            try:
                await self._probe_account_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "wechat_golem(%s): login status probe failed: %s",
                    self.meta().id,
                    exc,
                )
            try:
                await asyncio.wait_for(
                    self._shutdown_event.wait(),
                    timeout=max(0.05, float(self.account_probe_interval_s)),
                )
            except TimeoutError:
                pass

    async def _handle_stream_raw(self, raw: dict[str, Any]) -> None:
        """处理 SSE 流里的一条原始消息：群聊先读缓存并按需预热目录。

        缓存里完全没有该群成员目录（冷启动/首次见群）时，短暂等待一次
        ``group_profile``（有 single-flight 与短超时）；已有 stale 目录时
        只触发后台刷新，绝不阻塞消息投递。
        """
        hint_room, hint_name = inbound_room_hint(raw)
        members = None
        member_catalog = None
        group_name = ""
        if hint_room:
            group_name, members, member_catalog = self._group_context(
                hint_room,
                fallback_name=hint_name,
            )
            if not members and not member_catalog:
                warmed = await self._wait_for_cold_profile(
                    hint_room,
                    fallback_name=group_name or hint_name,
                )
                if warmed:
                    group_name, members, member_catalog = self._group_context(
                        hint_room,
                        fallback_name=hint_name,
                    )
        # 先用轻量 room hint 查成员上下文，再带上下文只解析一次。
        probe = parse_inbound(
            raw,
            members=members,
            member_catalog=member_catalog,
        )
        await self._handle_inbound(
            raw,
            members=members,
            group_name=group_name,
            member_catalog=member_catalog,
            inbound=probe,
        )

    async def run(self) -> None:
        logger.info(
            "wechat_golem(%s): starting, core=%s",
            self.meta().id,
            self.base_url,
        )
        self._startup_gate_active = True
        self._probe_done = False
        self._account_task = asyncio.create_task(self._refresh_account_loop())
        self._startup_watchdog = asyncio.create_task(
            self._startup_probe_watchdog()
        )
        try:
            async for raw in self.client.stream_messages():
                if self._shutdown_event.is_set():
                    break
                try:
                    await self._handle_stream_raw(raw)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - 单条坏消息绝不能终止 SSE 循环
                    logger.exception(
                        "wechat_golem(%s): inbound message handling failed, "
                        "continuing stream: %s",
                        self.meta().id,
                        exc,
                    )
                    continue
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.exception(
                "wechat_golem(%s): run failed: %s",
                self.meta().id,
                exc,
            )
        finally:
            await self._cancel_profile_tasks()
            if self._startup_watchdog is not None:
                self._startup_watchdog.cancel()
                try:
                    await self._startup_watchdog
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._startup_watchdog = None
            if self._account_task is not None:
                self._account_task.cancel()
                try:
                    await self._account_task
                except (asyncio.CancelledError, Exception):  # noqa: BLE001
                    pass
                self._account_task = None
            await self.client.close()

    async def terminate(self) -> None:
        self._shutdown_event.set()
        self._startup_gate_active = False
        await self._cancel_profile_tasks()
        for attr in ("_startup_watchdog", "_account_task"):
            task = getattr(self, attr)
            if task is None:
                continue
            setattr(self, attr, None)
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):  # noqa: BLE001
                pass
        await self.client.close()

    def get_stats(self) -> dict:
        stats = super().get_stats()
        stats["wechat_golem"] = {
            "base_url": self.base_url,
            "token_configured": bool(self.client.token),
            "account": self._self_wxid,
            "receipts": len(self._receipts),
            "group_names": len(self._group_names),
            "directory": self.directory.stats(),
            "media": {
                "download_images": self.download_images,
                "download_voice": self.download_voice,
                "download_video": self.download_video,
                "download_files": self.download_files,
                "transcribe_voice": self.transcribe_voice,
                "forward_record_render": self.forward_record_render,
                "forward_record_max_items": self.forward_record_max_items,
                "forward_record_max_images": self.forward_record_max_images,
                "cache_max_mb": self._int_config(
                    "media_cache_mb",
                    DEFAULT_CACHE_MAX_BYTES // (1024 * 1024),
                    16,
                ),
                "cache_ttl_h": self._int_config(
                    "media_cache_ttl_h",
                    DEFAULT_CACHE_TTL_S // 3600,
                    0,
                ),
            },
        }
        return stats
