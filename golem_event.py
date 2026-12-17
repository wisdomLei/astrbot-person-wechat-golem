"""AstrBot 事件对象：把 send / typing / streaming 落到 Golem 适配器。"""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING, Any

from astrbot.api.event import AstrMessageEvent, MessageChain
from astrbot.api.message_components import Plain
from astrbot.api.platform import Group

from .golem_host import resolve_poke_targets, split_pokes

if TYPE_CHECKING:  # pragma: no cover - 仅用于类型标注
    from .golem_adapter import GolemPlatformAdapter


class GolemMessageEvent(AstrMessageEvent):
    def __init__(
        self,
        message_str: str,
        message_obj: Any,
        platform_meta: Any,
        session_id: str,
        platform: "GolemPlatformAdapter",
    ) -> None:
        super().__init__(message_str, message_obj, platform_meta, session_id)
        self.platform = platform

    async def send(self, message: MessageChain) -> None:
        if message is None or not message.chain:
            return
        # Poke 组件不是文本，先拆出来走 /api/message/pat。
        raw_targets, rest = split_pokes(message.chain)
        if raw_targets is not None:
            receiver = self.get_session_id()
            for target in resolve_poke_targets(raw_targets, receiver):
                await self.platform.send_pat(receiver, target)
            if not rest:
                await super().send(message)
                return
            message = MessageChain(chain=rest)
        await self.platform.send_by_session(self.session, message)
        await super().send(message)

    async def send_pat(self, target_id: str | None = None) -> None:
        """发一次拍一拍；群里必须给 target_id，私聊省略则拍对端。"""
        receiver = self.get_session_id()
        target = str(target_id or "").strip()
        if not target and not receiver.endswith("@chatroom"):
            target = receiver
        await self.platform.send_pat(receiver, target)

    async def revoke(self, message_id: str) -> None:
        """撤回本适配器发出的一条消息（需要发送回执）。"""
        await self.platform.revoke_message(self.get_session_id(), message_id)

    def get_recall_notice(self) -> dict | None:
        """如果当前事件是入站撤回通知，返回通知详情，否则返回 None。"""
        raw = getattr(self.message_obj, "raw_message", None)
        if isinstance(raw, dict):
            for key in ("golem_event", "archive_event"):
                notice = raw.get(key)
                if isinstance(notice, dict) and notice.get("kind") == "recall":
                    return notice
        return None

    async def send_typing(self) -> None:
        await self.platform.start_typing(self.get_session_id())

    async def stop_typing(self) -> None:
        await self.platform.stop_typing(self.get_session_id())

    async def get_group(self, group_id: str | None = None, **kwargs) -> Group | None:
        return await self.platform.get_group(group_id or self.get_group_id(), **kwargs)

    async def send_streaming(self, generator, use_fallback: bool = False):
        """Golem 不支持真正的流式输出，按 weixin_oc 的方式降级。"""
        if not use_fallback:
            buffer: MessageChain | None = None
            async for chain in generator:
                if buffer is None:
                    buffer = chain
                else:
                    buffer.chain.extend(chain.chain)
            if buffer is None:
                return None
            await self.send(buffer)
            return await super().send_streaming(generator, use_fallback)

        buffer = ""
        async for chain in generator:
            if not isinstance(chain, MessageChain):
                continue
            for component in chain.chain:
                if not isinstance(component, Plain):
                    await self.send(MessageChain(chain=[component]))
                    await asyncio.sleep(1.2)
                    continue
                buffer += component.text
        if buffer.strip():
            await self.send(MessageChain([Plain(buffer)]))
        return await super().send_streaming(generator, use_fallback)
