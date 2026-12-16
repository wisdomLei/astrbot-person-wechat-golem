"""微信（Golem）AstrBot 插件入口。

插件本身不注册任何命令，只在初始化时导入平台适配器模块，让
``@register_platform_adapter("wechat_golem", ...)`` 完成注册。
真正生效的配置在 WebUI 的「平台」页（由适配器的 config_metadata 渲染）。
"""

from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import filter
from astrbot.api.star import Context, Star

from .golem_recall import inject_recent_recalls_into_request
from .golem_quote_prompt import inject_quoted_forward_into_request
from .golem_mention import inject_member_directory, rewrite_chain_mentions


def _event_group_id(event) -> str:
    """取群会话 ID；私聊返回空串。"""
    getter = getattr(event, "get_group_id", None)
    if callable(getter):
        try:
            group_id = str(getter() or "").strip()
        except Exception:  # noqa: BLE001
            group_id = ""
        if group_id:
            return group_id
    message_obj = getattr(event, "message_obj", None)
    group = getattr(message_obj, "group", None)
    group_id = str(getattr(group, "group_id", "") or "").strip()
    if group_id:
        return group_id
    session_id = str(getattr(event, "session_id", "") or "").strip()
    if not session_id:
        sid_getter = getattr(event, "get_session_id", None)
        if callable(sid_getter):
            try:
                session_id = str(sid_getter() or "").strip()
            except Exception:  # noqa: BLE001
                session_id = ""
    if session_id.endswith("@chatroom"):
        return session_id
    return ""


def _event_group_name(event) -> str:
    message_obj = getattr(event, "message_obj", None)
    group = getattr(message_obj, "group", None)
    return str(getattr(group, "group_name", "") or "").strip()


def _profile_catalog(profile) -> dict:
    if profile is None:
        return {}
    getter = getattr(profile, "mention_catalog", None)
    if callable(getter):
        try:
            catalog = getter()
        except Exception:  # noqa: BLE001
            return {}
        return catalog if isinstance(catalog, dict) else {}
    return {}


class WechatGolemPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        # 装饰器在导入时注册平台适配器。
        from .golem_adapter import GolemPlatformAdapter  # noqa: F401

        logger.info("wechat_golem: platform adapter registered.")

    @filter.on_llm_request()
    async def inject_recent_recalls(self, event, req) -> None:
        """把本会话近期的微信撤回通知（含原文）追加到 LLM 系统提示词。

        AstrBot 的群上下文只记录带 Plain/Image/Json 的消息；撤回事件保持
        空消息链，不会进入 ``platform_message_history`` 或 ``GroupChatContext``。
        因此由插件在每次 LLM 请求时按 ``unified_msg_origin`` 注入内存中的近期
        撤回通知，会话之间互相隔离。
        """
        try:
            if event.get_platform_name() != "wechat_golem":
                return
            injected = inject_recent_recalls_into_request(
                req,
                event.unified_msg_origin,
            )
            if injected:
                logger.debug(
                    "wechat_golem: injected recent recalls into LLM request (%s)",
                    event.unified_msg_origin,
                )
            if inject_quoted_forward_into_request(event, req):
                logger.debug(
                    "wechat_golem: injected quoted forward into LLM request (%s)",
                    event.unified_msg_origin,
                )
        except Exception as exc:  # noqa: BLE001 - 注入失败不影响正常 LLM 请求
            logger.warning(
                "wechat_golem: recall context injection failed: %s",
                exc,
            )

    def _resolve_adapter(self, event):
        """找到事件对应的 Golem 平台适配器（测试桩可用 event.platform）。"""
        platform = getattr(event, "platform", None)
        if platform is not None and getattr(platform, "directory", None) is not None:
            return platform
        context = getattr(self, "context", None)
        if context is None:
            return None
        try:
            platform_id = event.get_platform_id()
        except Exception:  # noqa: BLE001
            platform_id = ""
        if not platform_id:
            return None
        get_inst = getattr(context, "get_platform_inst", None)
        if not callable(get_inst):
            return None
        try:
            inst = get_inst(platform_id)
        except Exception:  # noqa: BLE001
            return None
        if inst is not None and getattr(inst, "directory", None) is not None:
            return inst
        return None

    async def _group_profile_for_event(self, event, group_id: str):
        """取群资料快照；快照过期/缺失时尝试刷新（失败返回 None）。"""
        adapter = self._resolve_adapter(event)
        directory = getattr(adapter, "directory", None) if adapter else None
        if directory is None:
            return None
        profile = None
        cached = getattr(directory, "cached_profile", None)
        if callable(cached):
            try:
                profile = cached(group_id)
            except Exception:  # noqa: BLE001
                profile = None
        needs_refresh = getattr(directory, "needs_refresh", None)
        refresh_needed = True
        if callable(needs_refresh):
            try:
                refresh_needed = bool(needs_refresh(group_id))
            except Exception:  # noqa: BLE001
                refresh_needed = True
        if profile is not None and not refresh_needed:
            return profile
        group_profile = getattr(directory, "group_profile", None)
        if not callable(group_profile):
            return profile
        try:
            return await group_profile(
                group_id,
                fallback_name=_event_group_name(event),
            )
        except Exception:  # noqa: BLE001 - 目录只是增强
            return profile

    @filter.on_llm_request()
    async def inject_group_members(self, event, req) -> None:
        """群聊 LLM 请求注入可 @ 的成员目录（仅 wechat_golem 群聊）。"""
        try:
            if event.get_platform_name() != "wechat_golem":
                return
            group_id = _event_group_id(event)
            if not group_id:
                return
            profile = await self._group_profile_for_event(event, group_id)
            catalog = _profile_catalog(profile)
            if not catalog:
                return
            if inject_member_directory(req, catalog):
                logger.debug(
                    "wechat_golem: injected group member directory (%s)",
                    event.unified_msg_origin,
                )
        except Exception as exc:  # noqa: BLE001 - 注入失败不影响正常 LLM 请求
            logger.warning(
                "wechat_golem: group member directory injection failed: %s",
                exc,
            )

    @filter.on_decorating_result()
    async def decorate_group_mentions(self, event) -> None:
        """发送前把回复里的 [@名字] 转成真实 At，并补全无 name 的 At。"""
        try:
            if event.get_platform_name() != "wechat_golem":
                return
            group_id = _event_group_id(event)
            if not group_id:
                return
            result = event.get_result()
            if result is None or not result.chain:
                return
            adapter = self._resolve_adapter(event)
            directory = getattr(adapter, "directory", None) if adapter else None
            cached = getattr(directory, "cached_profile", None) if directory else None
            if not callable(cached):
                return
            profile = cached(group_id)
            catalog = _profile_catalog(profile)
            if not catalog:
                return
            new_chain, changed = rewrite_chain_mentions(result.chain, catalog)
            if not changed:
                return
            result.chain = new_chain
            logger.debug(
                "wechat_golem: rewrote group mention markers (%s)",
                event.unified_msg_origin,
            )
        except Exception as exc:  # noqa: BLE001 - 改写失败不能影响回复发送
            logger.warning(
                "wechat_golem: group mention decoration failed: %s",
                exc,
            )

    @filter.on_llm_request()
    async def inject_quoted_forward(self, event, req) -> None:
        """引用合并转发正文未进入请求时的幂等兜底注入。

        AstrBot 主 Agent 正常会通过 ``Reply`` 生成 ``<Quoted Message>``；
        该钩子只在请求里还没有引用内容、且事件携带已解析的转发正文时追加，
        并保证重复调用不会重复注入。
        """
        try:
            if event.get_platform_name() != "wechat_golem":
                return
            if inject_quoted_forward_into_request(event, req):
                logger.debug(
                    "wechat_golem: injected quoted forward into LLM request (%s)",
                    event.unified_msg_origin,
                )
        except Exception as exc:  # noqa: BLE001 - 注入失败不影响正常 LLM 请求
            logger.warning(
                "wechat_golem: quoted forward injection failed: %s",
                exc,
            )
