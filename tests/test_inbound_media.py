"""入站富媒体与引用解析的单测。

所有下载都注入 FakeClient，不访问网络；重点验证“下载失败也不丢事件”，
以及引用、@、转义 XML 等真实报文形状。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
REPO_ROOT = PLUGIN_ROOT.parents[1]
for path in (str(PLUGIN_ROOT), str(REPO_ROOT)):
    if path not in sys.path:
        sys.path.insert(0, path)

from astrbot.api.message_components import (  # noqa: E402
    At,
    File,
    Image,
    Plain,
    Record,
    Reply,
    Video,
)

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_inbound_media import (  # noqa: E402
    InboundMediaService,
    build_rich_message,
    mention_components,
    parse_rich_inbound,
)
from plugins.wechat_golem.golem_mapper import parse_inbound  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
GIF = b"GIF89a" + b"\x00" * 32


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class FakeClient:
    """可配置的下载替身；fail=True 时所有下载都失败。"""

    def __init__(
        self,
        *,
        fail: bool = False,
        cdn_fail: bool = False,
        transcript: str = "",
        transcribe_fail: bool = False,
        payloads: dict[str, bytes] | None = None,
    ) -> None:
        self.fail = fail
        self.cdn_fail = cdn_fail
        self.transcript = transcript
        self.transcribe_fail = transcribe_fail
        self.payloads = payloads or {}
        self.calls: list[tuple[str, tuple, dict]] = []

    def _check(self, kind: str) -> bytes:
        if self.fail:
            raise RuntimeError("download failed")
        return self.payloads.get(kind, b"data")

    async def download_cdn_media(self, kind, file_id, key, *, name="", max_bytes=None):
        self.calls.append(("cdn", (kind, file_id, key), {"name": name}))
        if self.fail or self.cdn_fail:
            raise RuntimeError("cdn download failed")
        return self._check(kind), "image/png"

    async def download_external(self, url, *, max_bytes=None, timeout=60.0):
        self.calls.append(("external", (url,), {}))
        if self.fail:
            raise RuntimeError("external download failed")
        return self._check("emoji"), "image/gif"

    async def download_message_image(
        self, message_id, new_id, sender, size, *, max_bytes=None
    ):
        self.calls.append(("old_image", (message_id, new_id, sender, size), {}))
        if self.fail:
            raise RuntimeError("old image download failed")
        return self._check("old_image"), ""

    async def download_voice(
        self, message_id, new_id, size, *, name="voice.silk", max_bytes=None
    ):
        self.calls.append(("voice", (message_id, new_id, size), {"name": name}))
        if self.fail:
            raise RuntimeError("voice download failed")
        return self._check("voice"), "audio/silk"

    async def transcribe_voice(self, message_id, new_id, size, format_code=0):
        self.calls.append(("transcribe", (message_id, new_id, size, format_code), {}))
        if self.fail or self.transcribe_fail:
            raise RuntimeError("transcribe failed")
        return self.transcript


class MediaTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-media-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def service(self, client: FakeClient) -> InboundMediaService:
        return InboundMediaService(
            client,
            adapter_id="test",
            root=self.root,
            cache_max_bytes=1024 * 1024,
            cache_ttl_s=3600,
        )

    def build(
        self,
        fixture: str,
        client: FakeClient,
        *,
        members: dict | None = None,
        voice_transcribe: bool = True,
        download_images: bool = True,
        download_voice: bool = True,
        download_video: bool = True,
        download_files: bool = True,
    ):
        inbound = parse_inbound(load_fixture(fixture), members=members)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                members=members,
                media=self.service(client),
                voice_transcribe=voice_transcribe,
                download_images=download_images,
                download_voice=download_voice,
                download_video=download_video,
                download_files=download_files,
            )
        )


class ImageTests(MediaTestCase):
    def test_image_downloads_to_local_file(self) -> None:
        client = FakeClient(payloads={"image": PNG})
        message = self.build("image_message.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "[图片]")
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        self.assertTrue(Path(images[0].path).is_file())
        self.assertEqual(Path(images[0].path).read_bytes(), PNG)
        # 优先 CDN 直连，且用 cdnmidimgurl + aeskey。
        self.assertEqual(client.calls[0][1][0], "image")
        self.assertEqual(client.calls[0][1][1], "midfileid")

    def test_image_falls_back_to_old_api_then_placeholder(self) -> None:
        client = FakeClient(cdn_fail=True, payloads={"old_image": PNG})
        message = self.build("image_message.json", client)
        assert message is not None
        self.assertTrue(any(isinstance(item, Image) for item in message.message))
        self.assertIn("old_image", [call[0] for call in client.calls])

        failed = FakeClient(fail=True)
        message = self.build("image_message.json", failed)
        assert message is not None
        self.assertEqual(message.message_str, "[图片]")
        self.assertEqual(len(message.message), 1)
        self.assertIsInstance(message.message[0], Plain)
        self.assertEqual(message.message[0].text, "[图片]")

    def test_private_image_without_text_still_events(self) -> None:
        client = FakeClient(payloads={"image": PNG})
        message = self.build("private_image.json", client)
        assert message is not None
        self.assertEqual(message.type.name, "FRIEND_MESSAGE")
        self.assertTrue(any(isinstance(item, Image) for item in message.message))
        self.assertEqual(message.message_str, "[图片]")


class DownloadSwitchTests(MediaTestCase):
    def test_images_off_skips_download_and_uses_placeholder(self) -> None:
        client = FakeClient(payloads={"image": PNG})
        message = self.build("image_message.json", client, download_images=False)
        assert message is not None
        self.assertEqual(message.message_str, "[图片]")
        self.assertEqual(len(message.message), 1)
        self.assertIsInstance(message.message[0], Plain)
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        self.assertEqual(client.calls, [])

    def test_emoji_off_skips_download_and_uses_placeholder(self) -> None:
        client = FakeClient(payloads={"emoji": GIF})
        message = self.build("emoji_message.json", client, download_images=False)
        assert message is not None
        self.assertEqual(message.message_str, "[表情]")
        self.assertFalse(any(isinstance(item, Image) for item in message.message))
        self.assertEqual(client.calls, [])

    def test_video_off_skips_download_and_uses_placeholder(self) -> None:
        client = FakeClient(payloads={"video": b"MP4DATA"})
        message = self.build("video_message.json", client, download_video=False)
        assert message is not None
        self.assertEqual(message.message_str, "[视频]")
        self.assertEqual(len(message.message), 1)
        self.assertIsInstance(message.message[0], Plain)
        self.assertFalse(any(isinstance(item, Video) for item in message.message))
        self.assertEqual(client.calls, [])

    def test_files_off_keeps_name_without_download(self) -> None:
        client = FakeClient(payloads={"file": b"PDFDATA"})
        message = self.build("appmsg_file.json", client, download_files=False)
        assert message is not None
        self.assertEqual(message.message_str, "[文件] 季度报告.pdf")
        self.assertFalse(any(isinstance(item, File) for item in message.message))
        self.assertEqual(client.calls, [])

    def test_voice_off_with_transcribe_on_keeps_text_only(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="  语音内容  ")
        message = self.build("voice_message.json", client, download_voice=False)
        assert message is not None
        self.assertEqual(message.message_str, "语音内容")
        self.assertFalse(any(isinstance(item, Record) for item in message.message))
        self.assertTrue(any(
            isinstance(item, Plain) and item.text == "语音内容"
            for item in message.message
        ))
        self.assertEqual([call[0] for call in client.calls], ["transcribe"])

    def test_voice_off_and_transcribe_off_makes_no_requests(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="不该出现")
        message = self.build(
            "voice_message.json",
            client,
            download_voice=False,
            voice_transcribe=False,
        )
        assert message is not None
        self.assertEqual(message.message_str, "[语音]")
        self.assertEqual(len(message.message), 1)
        self.assertIsInstance(message.message[0], Plain)
        self.assertEqual(client.calls, [])


class VoiceTests(MediaTestCase):
    def test_voice_downloads_and_appends_transcript(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="  你好呀  ")
        message = self.build("voice_message.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "你好呀")
        records = [item for item in message.message if isinstance(item, Record)]
        self.assertEqual(len(records), 1)
        self.assertTrue(Path(records[0].path).is_file())
        self.assertTrue(any(
            isinstance(item, Plain) and item.text == "你好呀"
            for item in message.message
        ))
        self.assertEqual(client.calls[0][1][2], 42559)

    def test_voice_transcribe_switch_off(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="不该出现")
        message = self.build("voice_message.json", client, voice_transcribe=False)
        assert message is not None
        self.assertEqual(message.message_str, "[语音]")
        self.assertTrue(any(isinstance(item, Record) for item in message.message))
        self.assertNotIn("transcribe", [call[0] for call in client.calls])

    def test_voice_failure_degrades_to_placeholder(self) -> None:
        message = self.build("voice_message.json", FakeClient(fail=True))
        assert message is not None
        self.assertEqual(message.message_str, "[语音]")
        self.assertEqual(message.message[0].text, "[语音]")

    def test_real_voice_transcribe_uses_exact_new_id_and_xml_params(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="一二。")
        message = self.build("voice_message_real.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "一二。")
        self.assertTrue(any(isinstance(item, Record) for item in message.message))
        self.assertTrue(any(
            isinstance(item, Plain) and item.text == "一二。"
            for item in message.message
        ))
        download = next(call for call in client.calls if call[0] == "voice")
        self.assertEqual(
            download[1],
            (1002, 70000000000000002, 2534),
        )
        transcribe = next(call for call in client.calls if call[0] == "transcribe")
        self.assertEqual(
            transcribe[1],
            (1002, 70000000000000002, 2534, 4),
        )

    def test_empty_transcript_keeps_placeholder_without_warning(self) -> None:
        client = FakeClient(payloads={"voice": b"SILK"}, transcript="")
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warning:
            message = self.build("voice_message_real.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "[语音]")
        self.assertTrue(any(isinstance(item, Record) for item in message.message))
        self.assertFalse(any(
            isinstance(item, Plain) and item.text == "一二。"
            for item in message.message
        ))
        warning.assert_not_called()
        self.assertIn("transcribe", [call[0] for call in client.calls])

    def test_transcribe_error_warns_and_keeps_voice(self) -> None:
        client = FakeClient(
            payloads={"voice": b"SILK"},
            transcribe_fail=True,
        )
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warning:
            message = self.build("voice_message_real.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "[语音]")
        self.assertTrue(any(isinstance(item, Record) for item in message.message))
        warning.assert_called_once()
        self.assertIn("transcribe failed", str(warning.call_args))


class VideoAndEmojiTests(MediaTestCase):
    def test_video(self) -> None:
        client = FakeClient(payloads={"video": b"MP4DATA"})
        message = self.build("video_message.json", client)
        assert message is not None
        videos = [item for item in message.message if isinstance(item, Video)]
        self.assertEqual(len(videos), 1)
        self.assertTrue(Path(videos[0].path).is_file())
        self.assertEqual(message.message_str, "[视频]")

    def test_video_failure(self) -> None:
        message = self.build("video_message.json", FakeClient(fail=True))
        assert message is not None
        self.assertEqual(message.message_str, "[视频]")
        self.assertIsInstance(message.message[0], Plain)

    def test_emoji_downloads_external_gif(self) -> None:
        client = FakeClient(payloads={"emoji": GIF})
        message = self.build("emoji_message.json", client)
        assert message is not None
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        self.assertEqual(Path(images[0].path).suffix, ".gif")
        self.assertEqual(message.message_str, "[表情]")
        self.assertEqual(client.calls[0][0], "external")

    def test_emoji_failure(self) -> None:
        message = self.build("emoji_message.json", FakeClient(fail=True))
        assert message is not None
        self.assertEqual(message.message_str, "[表情]")
        self.assertIsInstance(message.message[0], Plain)


class AppmsgTests(MediaTestCase):
    def test_file_is_downloaded_and_named(self) -> None:
        client = FakeClient(payloads={"file": b"PDFDATA"})
        message = self.build("appmsg_file.json", client)
        assert message is not None
        files = [item for item in message.message if isinstance(item, File)]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].name, "季度报告.pdf")
        self.assertTrue(Path(files[0].file_).is_file())
        self.assertEqual(message.message_str, "[文件] 季度报告.pdf")

    def test_file_failure_keeps_name(self) -> None:
        message = self.build("appmsg_file.json", FakeClient(fail=True))
        assert message is not None
        self.assertEqual(message.message_str, "[文件] 季度报告.pdf")
        self.assertEqual(message.message[0].text, "[文件] 季度报告.pdf")

    def test_file_upload_notice_is_skipped_without_event(self) -> None:
        client = FakeClient()
        message = self.build("appmsg_file_upload_notice.json", client)
        self.assertIsNone(message)
        self.assertEqual(client.calls, [])

    def test_link_text_and_url(self) -> None:
        message = self.build("appmsg_link.json", FakeClient())
        assert message is not None
        self.assertIn("一篇文章", message.message_str)
        self.assertIn("https://mp.weixin.qq.com/s?__biz=abc&mid=1&idx=1", message.message_str)
        self.assertIsInstance(message.message[0], Plain)

    def test_channels_prefers_feed_author_and_skips_placeholder_url(self) -> None:
        message = self.build("appmsg_channels.json", FakeClient())
        assert message is not None
        self.assertIn("[视频号]", message.message_str)
        self.assertIn("Excel职场老法师", message.message_str)
        self.assertNotIn("support.weixin.qq.com", message.message_str)

    def test_escaped_appmsg_xml(self) -> None:
        message = self.build("appmsg_escaped.json", FakeClient())
        assert message is not None
        self.assertIn("转义链接", message.message_str)
        self.assertIn("https://example.com/a?x=1&y=2", message.message_str)

    def test_unescaped_ampersand_link_still_parsed(self) -> None:
        raw = {
            "id": 11,
            "new_id": 12,
            "type": 49,
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>未转义链接</title>"
                    "<type>5</type><url>https://example.com/a?x=1&y=2</url>"
                    "</appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                media=self.service(FakeClient()),
            )
        )
        assert message is not None
        self.assertIn("未转义链接", message.message_str)
        self.assertIn("https://example.com/a?x=1&y=2", message.message_str)

    def test_malformed_appmsg_degrades(self) -> None:
        raw = {
            "id": 1,
            "new_id": 2,
            "type": 49,
            "content": {"value": "wxid_sender:\n<msg><appmsg><title>坏掉的"},
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                media=self.service(FakeClient()),
            )
        )
        assert message is not None
        self.assertEqual(message.message_str, "[应用消息]")

    def test_no_text_but_attachment(self) -> None:
        message = self.build("appmsg_file.json", FakeClient(payloads={"file": b"X"}))
        assert message is not None
        self.assertTrue(message.message_str)
        self.assertTrue(any(isinstance(item, File) for item in message.message))


class QuoteTests(MediaTestCase):
    def test_quote_becomes_reply_at_head_and_wakes_bot(self) -> None:
        message = self.build("appmsg_refermsg.json", FakeClient())
        assert message is not None
        self.assertIsInstance(message.message[0], Reply)
        reply = message.message[0]
        self.assertEqual(str(reply.id), "2222222222222222222")
        # 被引用的是机器人自己的消息：sender_id 必须是适配器 ID，AstrBot
        # 的引用唤醒规则才会命中。
        self.assertEqual(str(reply.sender_id), "astrbot")
        self.assertEqual(reply.sender_nickname, "机器人")
        self.assertEqual(reply.message_str, "原话内容")
        self.assertEqual(message.message_str, "你说得对")
        self.assertTrue(getattr(message, "is_reply", False))
        self.assertEqual(message.quoted_text, "原话内容")

    def test_quote_from_other_member_keeps_sender(self) -> None:
        raw = {
            "id": 3,
            "new_id": 4,
            "type": 49,
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>收到</title><type>57</type>"
                    "<refermsg><type>1</type><svrid>99</svrid>"
                    "<chatusr>wxid_other</chatusr><displayname>张三</displayname>"
                    "<content>你好</content></refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(FakeClient()),
            )
        )
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(str(reply.sender_id), "wxid_other")
        self.assertEqual(reply.sender_nickname, "张三")


class MentionTests(MediaTestCase):
    def test_atuserlist_becomes_at_components(self) -> None:
        inbound = parse_inbound(
            load_fixture("group_at_message.json"),
            members={"wxid_bot": "机器人", "wxid_other": "李四"},
        )
        assert inbound is not None
        mentions = mention_components(inbound, {"wxid_bot": "机器人", "wxid_other": "李四"})
        self.assertEqual([str(item.qq) for item in mentions], ["wxid_bot", "wxid_other"])
        self.assertEqual([item.name for item in mentions], ["机器人", "李四"])

        parsed = parse_rich_inbound(
            inbound,
            self_id="astrbot",
            self_wxid="wxid_bot",
            members={"wxid_bot": "机器人", "wxid_other": "李四"},
        )
        self.assertEqual(parsed.text, "@机器人 你好")

    def test_adapter_text_message_carries_at(self) -> None:
        adapter, queue = self.make_adapter()
        asyncio.run(
            adapter._handle_inbound(
                load_fixture("group_at_message.json"),
                members={"wxid_bot": "机器人"},
            )
        )
        event = queue.get_nowait()
        self.assertTrue(any(
            isinstance(item, At) and str(item.qq) == "wxid_bot"
            for item in event.get_messages()
        ))

    def test_at_bot_normalizes_to_self_id(self) -> None:
        members = {"wxid_bot": "机器人", "wxid_other": "李四"}
        inbound = parse_inbound(
            load_fixture("group_at_message.json"),
            members=members,
        )
        assert inbound is not None

        mentions = mention_components(
            inbound,
            members,
            self_id="astrbot",
            self_wxid="wxid_bot",
        )
        self.assertEqual(
            [str(item.qq) for item in mentions],
            ["astrbot", "wxid_other"],
        )
        self.assertEqual([item.name for item in mentions], ["机器人", "李四"])

        parsed = parse_rich_inbound(
            inbound,
            self_id="astrbot",
            self_wxid="wxid_bot",
            members=members,
        )
        self.assertEqual(
            parsed.mentions,
            [("astrbot", "机器人"), ("wxid_other", "李四")],
        )

        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                members=members,
                media=self.service(FakeClient()),
            )
        )
        assert message is not None
        at_ids = [
            str(item.qq) for item in message.message if isinstance(item, At)
        ]
        self.assertEqual(at_ids, ["astrbot", "wxid_other"])

    def test_at_bot_normalizes_from_remind_path(self) -> None:
        raw = {
            "id": 21,
            "new_id": 22,
            "type": 1,
            "content": {"value": "wxid_sender:\n@机器人 你好"},
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "123@chatroom"},
            "room_id": "123@chatroom",
            "remind": ["wxid_bot", "wxid_other"],
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        members = {"wxid_bot": "机器人", "wxid_other": "李四"}

        mentions = mention_components(
            inbound,
            members,
            self_id="astrbot",
            self_wxid="wxid_bot",
        )
        self.assertEqual(
            [str(item.qq) for item in mentions],
            ["astrbot", "wxid_other"],
        )

    def test_at_bot_comparison_ignores_case_and_spaces(self) -> None:
        raw = {
            "id": 31,
            "new_id": 32,
            "type": 1,
            "content": {"value": "wxid_sender:\n@机器人 你好"},
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "123@chatroom"},
            "room_id": "123@chatroom",
            "source": (
                "<msgsource><atuserlist><![CDATA[ WXID_BOT , wxid_other ]]>"
                "</atuserlist></msgsource>"
            ),
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        mentions = mention_components(
            inbound,
            {"wxid_bot": "机器人", "wxid_other": "李四"},
            self_id="astrbot",
            self_wxid=" wxid_bot ",
        )
        self.assertEqual(
            [str(item.qq) for item in mentions],
            ["astrbot", "wxid_other"],
        )

    def test_at_without_self_wxid_keeps_raw_wxid(self) -> None:
        inbound = parse_inbound(load_fixture("group_at_message.json"))
        assert inbound is not None
        mentions = mention_components(inbound, self_id="astrbot")
        self.assertEqual(
            [str(item.qq) for item in mentions],
            ["wxid_bot", "wxid_other"],
        )
        # 有 self_wxid 但没有 self_id 时也不能产出空的 At.qq。
        mentions = mention_components(
            inbound,
            self_wxid="wxid_bot",
            self_id="",
        )
        self.assertEqual(
            [str(item.qq) for item in mentions],
            ["wxid_bot", "wxid_other"],
        )

    def test_adapter_text_message_at_bot_uses_self_id(self) -> None:
        adapter, queue = self.make_adapter()
        adapter._self_wxid = "wxid_bot"
        asyncio.run(
            adapter._handle_inbound(
                load_fixture("group_at_message.json"),
                members={"wxid_bot": "机器人", "wxid_other": "李四"},
            )
        )
        event = queue.get_nowait()
        at_ids = [
            str(item.qq)
            for item in event.get_messages()
            if isinstance(item, At)
        ]
        self.assertEqual(at_ids, ["test_adapter", "wxid_other"])

    def make_adapter(self):
        queue: asyncio.Queue = asyncio.Queue()
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            queue,
        )
        return adapter, queue


class CleanupTests(MediaTestCase):
    def test_prune_by_size_and_ttl(self) -> None:
        service = InboundMediaService(
            FakeClient(),
            adapter_id="test",
            root=self.root,
            cache_max_bytes=10,
            cache_ttl_s=3600,
        )
        old = service._directory("images") / "old.png"
        new = service._directory("images") / "new.png"
        old.write_bytes(b"12345678")
        new.write_bytes(b"abcdefgh")
        old_time = time.time() - 7200
        os.utime(old, (old_time, old_time))

        service.prune(force=True)

        self.assertFalse(old.exists())  # 超过 TTL
        self.assertTrue(new.exists())

        extra = service._directory("images") / "extra.png"
        extra.write_bytes(b"12345678")
        service.prune(force=True)
        self.assertLessEqual(
            sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file()),
            10,
        )


class CacheEvictionOrderTests(MediaTestCase):
    def test_prune_evicts_oldest_first_until_under_limit(self) -> None:
        service = InboundMediaService(
            FakeClient(),
            adapter_id="test",
            root=self.root,
            cache_max_bytes=10,
            cache_ttl_s=0,
        )
        directory = service._directory("images")
        oldest = directory / "oldest.png"
        middle = directory / "middle.png"
        newest = directory / "newest.png"
        oldest.write_bytes(b"12345678")
        middle.write_bytes(b"abcdefgh")
        newest.write_bytes(b"ABCDEFGH")
        now = time.time()
        os.utime(oldest, (now - 300, now - 300))
        os.utime(middle, (now - 200, now - 200))
        os.utime(newest, (now - 100, now - 100))

        service.prune(force=True)

        self.assertFalse(oldest.exists())
        self.assertFalse(middle.exists())
        self.assertTrue(newest.exists())
        self.assertLessEqual(
            sum(p.stat().st_size for p in self.root.rglob("*") if p.is_file()),
            10,
        )

    def test_prune_failure_does_not_break_saving(self) -> None:
        service = InboundMediaService(
            FakeClient(),
            adapter_id="test",
            root=self.root,
            cache_max_bytes=1024,
            cache_ttl_s=3600,
        )

        def boom(*args, **kwargs):
            raise OSError("prune failed")

        service.prune = boom  # type: ignore[method-assign]
        saved = service._save(
            "images",
            b"PNGDATA",
            name_hint="image.png",
            fallback_ext=".png",
        )
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), b"PNGDATA")


class AdapterInboundTests(MediaTestCase):
    def make_adapter(
        self,
        media: InboundMediaService,
        **config,
    ) -> tuple[GolemPlatformAdapter, asyncio.Queue]:
        queue: asyncio.Queue = asyncio.Queue()
        adapter = GolemPlatformAdapter(
            {
                "id": "test_adapter",
                "base_url": "http://127.0.0.1:1",
                "token": "",
                **config,
            },
            {},
            queue,
        )
        adapter._self_wxid = "wxid_bot"
        adapter.inbound_media = media
        return adapter, queue

    def test_media_failure_still_commits_event(self) -> None:
        adapter, queue = self.make_adapter(self.service(FakeClient(fail=True)))
        asyncio.run(adapter._handle_inbound(load_fixture("image_message.json")))
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_message_str(), "[图片]")
        self.assertIn("[图片]", event.message_obj.message[0].text)

    def test_media_success_commits_event(self) -> None:
        adapter, queue = self.make_adapter(
            self.service(FakeClient(payloads={"image": PNG}))
        )
        asyncio.run(adapter._handle_inbound(load_fixture("image_message.json")))
        event = queue.get_nowait()
        self.assertTrue(any(
            isinstance(item, Image) for item in event.get_messages()
        ))

    def test_download_images_off_reaches_media_layer(self) -> None:
        client = FakeClient(payloads={"image": PNG})
        adapter, queue = self.make_adapter(
            self.service(client),
            download_images=False,
        )
        asyncio.run(adapter._handle_inbound(load_fixture("image_message.json")))
        event = queue.get_nowait()
        self.assertEqual(event.get_message_str(), "[图片]")
        self.assertFalse(any(
            isinstance(item, Image) for item in event.get_messages()
        ))
        self.assertEqual(client.calls, [])

    def test_file_upload_notice_and_real_file_yield_one_file_event(self) -> None:
        client = FakeClient(payloads={"file": b"SMOKE"})
        adapter, queue = self.make_adapter(self.service(client))

        asyncio.run(
            adapter._handle_inbound(load_fixture("appmsg_file_upload_notice.json"))
        )
        self.assertTrue(queue.empty())
        self.assertEqual(client.calls, [])

        asyncio.run(adapter._handle_inbound(load_fixture("appmsg_file_real.json")))
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        files = [
            item for item in event.get_messages() if isinstance(item, File)
        ]
        self.assertEqual(len(files), 1)
        self.assertEqual(files[0].name, "smoke.txt")


if __name__ == "__main__":
    unittest.main()
