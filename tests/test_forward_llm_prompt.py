"""引用合并转发进入 LLM 请求：解析容错、回查与 on_llm_request 兜底注入。

所有 wxid/群号/消息 id/标题/昵称都是合成值；下载全部由 FakeClient 替身完成，
不访问网络。重点覆盖线上引用转发副本失真的几种形状，以及 AstrBot 已带
``<Quoted Message>`` 时不重复注入。
"""

from __future__ import annotations

import asyncio
import io
import os
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from PIL import Image as PILImage  # noqa: E402

from astrbot.api.message_components import Image, Plain, Reply  # noqa: E402
from astrbot.api.provider import ProviderRequest  # noqa: E402
from astrbot.core.agent.message import TextPart  # noqa: E402

from plugins.wechat_golem.golem_inbound_media import (  # noqa: E402
    InboundMediaService,
    build_rich_message,
)
from plugins.wechat_golem.golem_mapper import parse_inbound  # noqa: E402
from plugins.wechat_golem.main import WechatGolemPlugin  # noqa: E402

SCOPE = "astrbot:GroupMessage:123@chatroom"
FILE_A = "a1" * 97
KEY_A = "0a" * 16
THUMB_A = "d4" * 97
THUMB_KEY = "1b" * 16


def _png() -> bytes:
    buffer = io.BytesIO()
    PILImage.new("RGB", (8, 8), (12, 34, 56)).save(buffer, format="PNG")
    return buffer.getvalue()


PNG = _png()


class FakeClient:
    async def download_cdn_media(
        self, kind, file_id, key, *, name="", max_bytes=None
    ):
        return PNG, "image/png"

    async def download_external(self, url, *, max_bytes=None, timeout=60.0):
        raise RuntimeError("unused")

    async def download_message_image(
        self, message_id, new_id, sender, size, *, max_bytes=None
    ):
        raise RuntimeError("unused")


def record_xml() -> str:
    return (
        "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
        "<recorditem><recordinfo><title>群聊的聊天记录</title>"
        '<datalist count="2">'
        '<dataitem datatype="1"><datadesc>你好</datadesc>'
        "<sourcename>甲</sourcename><sourcetime>2026-01-02 10:00:01</sourcetime>"
        "</dataitem>"
        '<dataitem datatype="2"><datadesc>[图片]</datadesc>'
        "<sourcename>乙</sourcename><sourcetime>2026-01-02 10:00:02</sourcetime>"
        f"<cdndataurl>{FILE_A}</cdndataurl><cdndatakey>{KEY_A}</cdndatakey>"
        f"<cdnthumburl>{THUMB_A}</cdnthumburl><cdnthumbkey>{THUMB_KEY}</cdnthumbkey>"
        "</dataitem></datalist></recordinfo></recorditem></appmsg></msg>"
    )


def forward_raw(*, new_id: int = 3019, core_id: int = 1019) -> dict:
    return {
        "sender": {"value": "wxid_sender"},
        "receiver": {"value": "wxid_bot"},
        "create_time": 1700000000,
        "id": core_id,
        "new_id": new_id,
        "type": 49,
        "room_id": "123@chatroom",
        "room_name": "测试群",
        "content": {"value": f"wxid_sender:\n{record_xml()}"},
    }


def _escape(xml: str) -> str:
    return xml.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def quoted_forward_raw(
    *,
    svrid: str = "3019",
    newid: str = "3019",
    inner: str | None = None,
    content_override: str | None = None,
    outer_title: str = "这啥",
    outer_extra: str = "",
) -> dict:
    if content_override is not None:
        content_xml = content_override
    else:
        inner = inner if inner is not None else (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
            "<recorditem></recorditem></appmsg></msg>"
        )
        content_xml = _escape(inner)
    refer = (
        "<refermsg><type>49</type>"
        f"<svrid>{svrid}</svrid><newid>{newid}</newid>"
        "<displayname>甲</displayname><chatusr>wxid_sender</chatusr>"
        f"<content>{content_xml}</content></refermsg>"
    )
    return {
        "sender": {"value": "wxid_sender"},
        "receiver": {"value": "wxid_bot"},
        "create_time": 1700000000,
        "id": 71,
        "new_id": 70,
        "type": 49,
        "room_id": "123@chatroom",
        "room_name": "测试群",
        "content": {
            "value": (
                "wxid_sender:\n<msg><appmsg>"
                f"<title>{outer_title}</title>{outer_extra}<type>57</type>{refer}"
                "</appmsg></msg>"
            )
        },
    }


class FakeEvent:
    def __init__(self, message_obj, *, platform_name: str = "wechat_golem") -> None:
        self.message_obj = message_obj
        self._platform_name = platform_name
        self.unified_msg_origin = SCOPE

    def get_platform_name(self) -> str:
        return self._platform_name


class _Base(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-forward-llm-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name) / "inbound"

    def service(self, client=None) -> InboundMediaService:
        return InboundMediaService(
            client or FakeClient(),
            adapter_id="astrbot",
            root=self.root,
            forward_index_root=self.root.parent / "forward_records",
        )

    def build(self, raw: dict, *, service=None, **kwargs):
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=service or self.service(),
                **kwargs,
            )
        )

    def seed_forward(self) -> None:
        forward = self.build(forward_raw())
        assert forward is not None


class QuotedForwardResolveEdgeTests(_Base):
    def test_real_preview_des_with_zero_datalist_resolves_full_text_and_images(self) -> None:
        self.seed_forward()
        inner = (
            "<msg><appmsg><title>群聊的聊天记录</title><des>甲: 你好\n乙: 图片</des>"
            "<type>19</type><recorditem><recordinfo><title>群聊的聊天记录</title>"
            '<datalist count="0"></datalist></recordinfo></recorditem></appmsg></msg>'
        )
        message = self.build(quoted_forward_raw(inner=inner))
        assert message is not None
        self.assertIn("- [甲 10:00] 你好", message.quoted_text)
        self.assertIn("- [乙 10:00] [图片]", message.quoted_text)
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(reply.message_str, message.quoted_text)
        self.assertEqual(
            len([item for item in reply.chain if isinstance(item, Image)]), 1
        )

    def test_malformed_outer_xml_still_recovers_refermsg(self) -> None:
        self.seed_forward()
        raw = quoted_forward_raw(outer_title="看这个 & 那个")
        message = self.build(raw)
        assert message is not None
        self.assertIn("- [甲 10:00] 你好", message.quoted_text)
        self.assertTrue(getattr(message, "quoted_forward", False))
        first = message.message[0]
        self.assertIsInstance(first, Reply)
        self.assertIn("- [乙 10:00] [图片]", first.message_str)

    def test_empty_refermsg_content_type49_resolves_from_forward_index(self) -> None:
        self.seed_forward()
        message = self.build(quoted_forward_raw(content_override=""))
        assert message is not None
        self.assertIn("- [甲 10:00] 你好", message.quoted_text)
        self.assertIn("[图片]", message.quoted_text)
        first = message.message[0]
        self.assertIsInstance(first, Reply)
        self.assertIn("- [甲 10:00] 你好", first.message_str)

    def test_plain_placeholder_content_type49_resolves_from_forward_index(self) -> None:
        self.seed_forward()
        message = self.build(
            quoted_forward_raw(content_override="[应用消息]")
        )
        assert message is not None
        self.assertIn("- [甲 10:00] 你好", message.quoted_text)

    def test_text_lookup_still_works_when_image_limit_is_zero(self) -> None:
        self.seed_forward()
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record",
            return_value=None,
        ):
            message = self.build(
                quoted_forward_raw(),
                forward_record_max_images=0,
            )
        assert message is not None
        self.assertIn("- [甲 10:00] 你好", message.quoted_text)
        self.assertIn("- [乙 10:00] [图片]", message.quoted_text)
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))


class ForwardPromptInjectionTests(_Base):
    def setUp(self) -> None:
        super().setUp()
        self.plugin = WechatGolemPlugin(None)

    def quote_message(self, raw: dict | None = None):
        self.seed_forward()
        message = self.build(raw or quoted_forward_raw())
        assert message is not None
        return message

    def test_hook_injects_forward_text_and_placeholder_into_prompt(self) -> None:
        message = self.quote_message()
        event = FakeEvent(message)
        req = ProviderRequest(prompt="@机器人", system_prompt="BASE")
        asyncio.run(self.plugin.inject_quoted_forward(event, req))
        self.assertIn("[聊天记录] 群聊的聊天记录", req.prompt)
        self.assertIn("- [甲 10:00] 你好", req.prompt)
        self.assertIn("- [乙 10:00] [图片]", req.prompt)
        self.assertIn("@机器人", req.prompt)
        # 再次调用或另一个 on_llm_request 钩子不得重复注入。
        first_prompt = req.prompt
        asyncio.run(self.plugin.inject_quoted_forward(event, req))
        asyncio.run(self.plugin.inject_recent_recalls(event, req))
        self.assertEqual(req.prompt, first_prompt)
        self.assertEqual(req.prompt.count("[聊天记录] 群聊的聊天记录"), 1)
        context = asyncio.run(req.assemble_context())
        self.assertIn("- [乙 10:00] [图片]", str(context["content"]))

    def test_existing_quoted_part_is_not_duplicated(self) -> None:
        message = self.quote_message()
        existing = (
            "<Quoted Message>\n(甲): [聊天记录] 群聊的聊天记录\n"
            "- [甲 10:00] 你好\n- [乙 10:00] [图片]\n</Quoted Message>"
        )
        req = ProviderRequest(
            prompt="@机器人",
            extra_user_content_parts=[TextPart(text=existing)],
        )
        asyncio.run(self.plugin.inject_quoted_forward(FakeEvent(message), req))
        self.assertEqual(req.prompt, "@机器人")
        self.assertEqual(len(req.extra_user_content_parts), 1)

    def test_event_without_reply_still_injects_from_forward_metadata(self) -> None:
        message = self.quote_message()
        message.message = [
            item for item in message.message if not isinstance(item, Reply)
        ]
        event = FakeEvent(message)
        req = ProviderRequest(prompt="@机器人")
        asyncio.run(self.plugin.inject_quoted_forward(event, req))
        self.assertIn("- [甲 10:00] 你好", req.prompt)
        self.assertIn("[图片]", req.prompt)

    def test_normal_text_quote_is_not_injected_by_forward_hook(self) -> None:
        raw = {
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
            "create_time": 1700000000,
            "id": 5,
            "new_id": 6,
            "type": 49,
            "room_id": "123@chatroom",
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>你说得对</title>"
                    "<type>57</type><refermsg><type>1</type><svrid>99</svrid>"
                    "<displayname>甲</displayname><chatusr>wxid_other</chatusr>"
                    "<content>原话内容</content></refermsg></appmsg></msg>"
                )
            },
        }
        message = self.build(raw)
        assert message is not None
        self.assertEqual(message.quoted_text, "原话内容")
        req = ProviderRequest(prompt="你说得对")
        asyncio.run(self.plugin.inject_quoted_forward(FakeEvent(message), req))
        self.assertEqual(req.prompt, "你说得对")

    def test_other_platform_is_ignored(self) -> None:
        message = self.quote_message()
        req = ProviderRequest(prompt="@机器人")
        asyncio.run(
            self.plugin.inject_quoted_forward(
                FakeEvent(message, platform_name="other_platform"),
                req,
            )
        )
        self.assertEqual(req.prompt, "@机器人")

    def test_recall_and_forward_injection_coexist(self) -> None:
        from plugins.wechat_golem.golem_recall import default_recall_store

        store = default_recall_store()
        store.clear()
        self.addCleanup(store.clear)
        store.record(
            SCOPE,
            {
                "kind": "recall",
                "target_message_id": "55",
                "text": "撤回了一条消息",
                "operator_name": "甲",
                "author_name": "甲",
                "recalled_text": "撤回原文",
            },
            timestamp=1_800_000_000,
        )
        message = self.quote_message()
        req = ProviderRequest(prompt="@机器人", system_prompt="BASE")
        asyncio.run(self.plugin.inject_recent_recalls(FakeEvent(message), req))
        self.assertIn("撤回原文", req.system_prompt)
        self.assertIn("- [甲 10:00] 你好", req.prompt)


if __name__ == "__main__":
    unittest.main()
