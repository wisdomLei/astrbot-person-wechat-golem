"""入站富媒体与引用解析的单测。

所有下载都注入 FakeClient，不访问网络；重点验证“下载失败也不丢事件”，
以及引用、@、转义 XML 等真实报文形状。
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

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
from plugins.wechat_golem.golem_client import GolemAPIError  # noqa: E402
from plugins.wechat_golem.golem_inbound_media import (  # noqa: E402
    InboundMediaService,
    build_rich_message,
    mention_components,
    parse_forward_record,
    parse_rich_inbound,
    render_forward_record,
)
from plugins.wechat_golem.golem_mapper import parse_inbound  # noqa: E402

from PIL import Image as PILImage  # noqa: E402

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def _encode_image(fmt: str, size: tuple[int, int] = (8, 8)) -> bytes:
    image = PILImage.new("RGB", size)
    pixels = image.load()
    assert pixels is not None
    for y in range(size[1]):
        for x in range(size[0]):
            pixels[x, y] = ((x * 37) % 256, (y * 53) % 256, ((x + y) * 29) % 256)
    buffer = io.BytesIO()
    image.save(buffer, format=fmt)
    return buffer.getvalue()


PNG = _encode_image("PNG")
GIF = _encode_image("GIF")
JPEG = _encode_image("JPEG", size=(64, 64))
TRUNCATED_JPEG = JPEG[: max(32, len(JPEG) * 2 // 3)]


def _assert_full_decode(data: bytes) -> None:
    with PILImage.open(io.BytesIO(data)) as image:
        image.load()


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
        cdn_payloads: dict[str, bytes] | None = None,
        content_types: dict[str, str] | None = None,
    ) -> None:
        self.fail = fail
        self.cdn_fail = cdn_fail
        self.transcript = transcript
        self.transcribe_fail = transcribe_fail
        self.payloads = payloads or {}
        self.cdn_payloads = cdn_payloads or {}
        self.content_types = content_types or {}
        self.calls: list[tuple[str, tuple, dict]] = []

    def _check(self, kind: str) -> bytes:
        if self.fail:
            raise RuntimeError("download failed")
        return self.payloads.get(kind, b"data")

    async def download_cdn_media(self, kind, file_id, key, *, name="", max_bytes=None):
        self.calls.append(("cdn", (kind, file_id, key), {"name": name}))
        if self.fail or self.cdn_fail:
            raise RuntimeError("cdn download failed")
        data = self.cdn_payloads.get(file_id, self.payloads.get(kind, b"data"))
        return data, self.content_types.get(kind, "image/png")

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
        return self._check("old_image"), self.content_types.get("old_image", "")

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


class _IdentityClient(FakeClient):
    """只接受指定 (message_id, new_id, sender) 组合的消息取图替身。"""

    def __init__(
        self,
        accept: set[tuple[int, int, str]],
        *,
        error: Exception | None = None,
        **kwargs,
    ) -> None:
        super().__init__(**kwargs)
        self.accept = accept
        self.error = error

    async def download_message_image(
        self, message_id, new_id, sender, size, *, max_bytes=None
    ):
        self.calls.append(("old_image", (message_id, new_id, sender, size), {}))
        if self.error is not None:
            raise self.error
        if (message_id, new_id, sender) not in self.accept:
            raise RuntimeError("message not found")
        return PNG, "image/png"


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
            forward_index_root=self.root / "forward_records",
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
        forward_record_render: bool = True,
        forward_record_max_items: int = 50,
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
                forward_record_render=forward_record_render,
                forward_record_max_items=forward_record_max_items,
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

    def test_truncated_image_switches_to_next_source(self) -> None:
        client = FakeClient(
            cdn_payloads={
                "midfileid": TRUNCATED_JPEG,
                "thumbfileid": PNG,
            },
            content_types={"image": "image/jpeg"},
        )
        message = self.build("image_message.json", client)
        assert message is not None
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        self.assertEqual(Path(images[0].path).read_bytes(), PNG)
        cdn_calls = [call for call in client.calls if call[0] == "cdn"]
        self.assertEqual(len(cdn_calls), 2)
        self.assertEqual(cdn_calls[0][1][1], "midfileid")
        self.assertEqual(cdn_calls[1][1][1], "thumbfileid")

    def test_truncated_all_sources_reencodes_fallback(self) -> None:
        # 主来源截断后继续尝试其它来源；全部只拿到截断图时重编码兜底。
        client = FakeClient(
            cdn_fail=True,
            payloads={"old_image": TRUNCATED_JPEG},
            content_types={"old_image": "image/jpeg"},
        )
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warn:
            message = self.build("image_message.json", client)
        assert message is not None
        images = [item for item in message.message if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        saved = Path(images[0].path).read_bytes()
        _assert_full_decode(saved)
        self.assertTrue(saved.startswith((b"\xff\xd8\xff", b"\x89PNG")))
        self.assertTrue(warn.called)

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


class ForwardRecordTests(MediaTestCase):
    """合并转发聊天记录（appmsg type=19）的解析与渲染。"""

    def forward_raw(self, title: str, body: str) -> dict:
        return {
            "id": 40,
            "new_id": 41,
            "type": 49,
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg>"
                    f"<title>{title}</title><type>19</type>{body}"
                    "</appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }

    def build_raw(self, raw: dict, **kwargs):
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(FakeClient()),
                **kwargs,
            )
        )

    def test_text_image_and_link_items_are_rendered(self) -> None:
        message = self.build("appmsg_forward_record.json", FakeClient())
        assert message is not None
        lines = message.message_str.splitlines()
        self.assertEqual(lines[0], "[聊天记录] 群聊的聊天记录")
        self.assertIn("- [甲 19:55] 你好", lines)
        self.assertIn("- [乙 19:56] [图片]", lines)
        self.assertIn("- [乙 19:57] [链接] 一篇文章", lines)
        self.assertIsInstance(message.message[0], Plain)

    def test_switch_off_keeps_existing_placeholder(self) -> None:
        message = self.build(
            "appmsg_forward_record.json",
            FakeClient(),
            forward_record_render=False,
        )
        assert message is not None
        self.assertEqual(message.message_str, "[聊天记录] 群聊的聊天记录")
        self.assertNotIn("- [", message.message_str)

    def test_max_items_config_truncates_and_notes_omitted(self) -> None:
        message = self.build(
            "appmsg_forward_record.json",
            FakeClient(),
            forward_record_max_items=2,
        )
        assert message is not None
        lines = message.message_str.splitlines()
        self.assertEqual(lines[0], "[聊天记录] 群聊的聊天记录")
        self.assertEqual(sum(1 for line in lines if line.startswith("- ")), 2)
        self.assertEqual(lines[-1], "…（已省略 1 条）")

    def test_empty_recorditem_keeps_header_only(self) -> None:
        message = self.build_raw(
            self.forward_raw("空记录", "<recorditem></recorditem>")
        )
        assert message is not None
        self.assertEqual(message.message_str, "[聊天记录] 空记录")

    def test_bad_nested_xml_degrades_to_header(self) -> None:
        # 外层 XML 合法，CDATA 里的记录结构坏掉：不渲染条目，也不抛异常。
        body = (
            "<recorditem><![CDATA[<recordinfo><title>坏</title><datalist>"
            "<dataitem>oops</datalist></recordinfo>]]></recorditem>"
        )
        message = self.build_raw(self.forward_raw("坏记录", body))
        assert message is not None
        self.assertEqual(message.message_str, "[聊天记录] 坏记录")

    def test_malformed_outer_xml_still_keeps_title(self) -> None:
        raw = {
            "id": 50,
            "new_id": 51,
            "type": 49,
            "content": {
                "value": "wxid_sender:\n<msg><appmsg><title>残缺记录</title><type>19</type>"
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        message = self.build_raw(raw)
        assert message is not None
        self.assertIn("残缺记录", message.message_str)
        self.assertNotIn("<", message.message_str)

    def test_nested_record_expands_one_level_only(self) -> None:
        inner = (
            "<recordinfo><title>子记录</title><datalist count=\"1\">"
            "<dataitem datatype=\"1\"><datadesc>子消息</datadesc>"
            "<sourcename>子甲</sourcename><sourcetime>2026-11-23 20:01:00</sourcetime>"
            "</dataitem></datalist></recordinfo>"
        )
        body = (
            "<recorditem><recordinfo><title>外层记录</title><datalist count=\"2\">"
            "<dataitem datatype=\"1\"><datadesc>外层消息</datadesc>"
            "<sourcename>甲</sourcename><sourcetime>2026-11-23 19:55:00</sourcetime>"
            "</dataitem>"
            "<dataitem datatype=\"1\"><datadesc>嵌套</datadesc>"
            "<sourcename>甲</sourcename><sourcetime>2026-11-23 19:56:00</sourcetime>"
            f"{inner}</dataitem></datalist></recordinfo></recorditem>"
        )
        message = self.build_raw(self.forward_raw("外层记录", body))
        assert message is not None
        lines = message.message_str.splitlines()
        self.assertIn("- [甲 19:56] [聊天记录] 子记录（1条）", lines)
        self.assertIn("  - [子甲 20:01] 子消息", lines)

    def test_long_record_truncates_total_length(self) -> None:
        payload = "长" * 800
        items = "".join(
            f"<dataitem datatype=\"1\"><datadesc>{payload}</datadesc>"
            f"<sourcename>甲</sourcename><sourcetime>2026-11-23 19:55:31</sourcetime>"
            "</dataitem>"
            for _ in range(30)
        )
        body = (
            f"<recorditem><title>大记录</title><datalist count=\"30\">{items}"
            "</datalist></recorditem>"
        )
        message = self.build_raw(self.forward_raw("大记录", body))
        assert message is not None
        self.assertIn("…（已省略", message.message_str)
        self.assertLess(len(message.message_str), 9000)
        item_lines = [
            line for line in message.message_str.splitlines()
            if line.startswith("- ")
        ]
        self.assertTrue(item_lines)
        self.assertTrue(item_lines[0].endswith("…"))
        self.assertLessEqual(len(item_lines[0]), 530)

    def test_parse_forward_record_handles_cdata_and_types(self) -> None:
        record_xml = (
            "<recordinfo><title>记录</title><datalist count=\"4\">"
            "<dataitem datatype=\"2\"></dataitem>"
            "<dataitem datatype=\"4\"><datadesc>[视频]</datadesc></dataitem>"
            "<dataitem datatype=\"5\"><datatitle>标题</datatitle></dataitem>"
            "<dataitem datatype=\"1\"><datadesc>正文</datadesc></dataitem>"
            "</datalist></recordinfo>"
        )
        record = parse_forward_record(
            f"<msg><appmsg><title>记录</title><type>19</type>"
            f"<recorditem><![CDATA[{record_xml}]]></recorditem></appmsg></msg>"
        )
        assert record is not None
        self.assertEqual([item.text for item in record.items], [
            "[图片]", "[视频]", "[链接] 标题", "正文",
        ])
        self.assertEqual(record.count, 4)

    def test_quoted_forward_record_expands(self) -> None:
        record_xml = (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type><recorditem>"
            "<recordinfo><title>群聊的聊天记录</title><datalist count=\"1\">"
            "<dataitem datatype=\"2\"><datadesc>[图片]</datadesc>"
            "<sourcename>乙</sourcename><sourcetime>2026-11-23 19:56:02</sourcetime>"
            "</dataitem></datalist></recordinfo></recorditem></appmsg></msg>"
        )
        escaped = (
            record_xml.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        raw = {
            "id": 60,
            "new_id": 61,
            "type": 49,
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>这啥</title><type>57</type>"
                    "<refermsg><type>49</type><displayname>甲</displayname>"
                    "<chatusr>wxid_other</chatusr>"
                    f"<content>{escaped}</content></refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        message = self.build_raw(raw)
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertIn("[聊天记录] 群聊的聊天记录", reply.message_str)
        self.assertIn("- [乙 19:56] [图片]", reply.message_str)

        off = self.build_raw(raw, forward_record_render=False)
        assert off is not None
        self.assertEqual(off.message[0].message_str, "[聊天记录] 群聊的聊天记录")

    def test_render_never_outputs_raw_xml(self) -> None:
        items = (
            "<dataitem datatype=\"1\"><datadesc>&lt;msg&gt;原始&lt;/msg&gt;</datadesc>"
            "<sourcename>甲</sourcename><sourcetime>2026-11-23 19:55:31</sourcetime>"
            "</dataitem>"
        )
        body = f"<recorditem><title>记录</title><datalist count=\"1\">{items}</datalist></recorditem>"
        message = self.build_raw(self.forward_raw("记录", body))
        assert message is not None
        self.assertNotIn("<msg", message.message_str)
        self.assertNotIn("原始", message.message_str)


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


class QuotedImageTests(MediaTestCase):
    """引用图片：refermsg/content 里的 <img> 与直接发图共用下载链路。"""

    def test_quoted_image_downloads_from_public_url(self) -> None:
        client = FakeClient(payloads={"emoji": PNG})
        message = self.build("appmsg_refermsg_image.json", client)
        assert message is not None
        self.assertEqual(message.message_str, "史官 记录 风景 自拍")

        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(str(reply.id), "3333333333333333333")
        self.assertEqual(str(reply.sender_id), "wxid_other")
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        self.assertEqual(Path(images[0].path).read_bytes(), PNG)
        self.assertEqual(
            client.calls,
            [("external", ("https://cdn.example.com/quoted-big.jpg",), {})],
        )
        self.assertEqual(message.quoted_media_kind, "image")
        self.assertEqual(message.quoted_media_state, "fetched")
        self.assertEqual(message.quoted_media_type, "3")

        inbound = parse_inbound(load_fixture("appmsg_refermsg_image.json"))
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        quote = parsed.quote
        assert quote is not None
        self.assertEqual(quote.media_kind, "image")
        self.assertEqual(len(quote.media), 1)
        spec = quote.media[0]
        self.assertEqual(spec.kind, "image")
        self.assertEqual(spec.url, "https://cdn.example.com/quoted-big.jpg")
        self.assertEqual(len(spec.key), 32)
        self.assertEqual(spec.size, 4096)
        self.assertEqual(spec.message_id, 3333333333333333333)
        self.assertEqual(spec.new_id, 4444444444444444444)
        self.assertEqual(spec.sender, "wxid_other")

    def test_quoted_image_uses_cdn_id_and_aeskey(self) -> None:
        client = FakeClient(payloads={"image": PNG})
        message = self.build("appmsg_refermsg_image_cdn.json", client)
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertTrue(any(isinstance(item, Image) for item in reply.chain))
        self.assertEqual(message.quoted_media_state, "fetched")

        inbound = parse_inbound(load_fixture("appmsg_refermsg_image_cdn.json"))
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        spec = parsed.quote.media[0]
        # 没有 HTTP URL 时保留不透明 file id + 缩略图兜底对。
        self.assertEqual(spec.url, "")
        self.assertEqual(spec.file_id, "305f020100044b30490201000204aa9acd7e")
        self.assertEqual(spec.alt_file_id, "305f020100044b30490201000204aa9acd7f")
        self.assertEqual(len(spec.key), 32)
        self.assertEqual(len(spec.alt_key), 32)
        self.assertEqual(
            client.calls,
            [("cdn", ("image", spec.file_id, spec.key), {"name": ""})],
        )

    def test_quoted_image_truncated_switches_to_alt_cdn(self) -> None:
        inbound = parse_inbound(load_fixture("appmsg_refermsg_image_cdn.json"))
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        spec = parsed.quote.media[0]
        self.assertTrue(spec.alt_file_id)
        client = FakeClient(
            cdn_payloads={
                spec.file_id: TRUNCATED_JPEG,
                spec.alt_file_id: PNG,
            },
            content_types={"image": "image/jpeg"},
        )
        message = self.build("appmsg_refermsg_image_cdn.json", client)
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        _assert_full_decode(Path(images[0].path).read_bytes())
        self.assertEqual(message.quoted_media_state, "fetched")
        cdn_calls = [call for call in client.calls if call[0] == "cdn"]
        self.assertEqual(len(cdn_calls), 2)
        self.assertEqual(cdn_calls[0][1][1], spec.file_id)
        self.assertEqual(cdn_calls[1][1][1], spec.alt_file_id)

    def test_quoted_image_truncated_all_sources_reencodes_fallback(self) -> None:
        inbound = parse_inbound(load_fixture("appmsg_refermsg_image_cdn.json"))
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        spec = parsed.quote.media[0]
        client = FakeClient(
            cdn_payloads={
                spec.file_id: TRUNCATED_JPEG,
                spec.alt_file_id: TRUNCATED_JPEG,
            },
            payloads={"old_image": TRUNCATED_JPEG},
            content_types={"image": "image/jpeg", "old_image": "image/jpeg"},
        )
        message = self.build("appmsg_refermsg_image_cdn.json", client)
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        _assert_full_decode(Path(images[0].path).read_bytes())
        self.assertEqual(message.quoted_media_state, "fetched")

    def test_quoted_image_falls_back_to_current_message_identity(self) -> None:
        raw = {
            "id": 10,
            "new_id": 20,
            "type": 49,
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>引用</title><type>57</type>"
                    "<refermsg><type>3</type>"
                    "<content>&lt;img cdnbigimgurl=\"quoted-file-id\" "
                    "aeskey=\"0123456789abcdef0123456789abcdef\" length=\"4096\"/&gt;"
                    "</content></refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        spec = parsed.quote.media[0]
        self.assertEqual(spec.message_id, 0)
        self.assertEqual(spec.new_id, 0)
        self.assertEqual(spec.sender, "")

        client = FakeClient(cdn_fail=True, payloads={"old_image": PNG})
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        old_calls = [call for call in client.calls if call[0] == "old_image"]
        self.assertEqual(len(old_calls), 1)
        self.assertEqual(old_calls[0][1], (10, 20, "wxid_sender", 4096))
        self.assertEqual(message.quoted_media_state, "fetched")

    def test_quoted_image_failure_keeps_quote_and_marks_failed(self) -> None:
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.logger.warning"
        ) as warn:
            message = self.build("appmsg_refermsg_image.json", FakeClient(fail=True))
        assert message is not None
        self.assertEqual(message.message_str, "史官 记录 风景 自拍")
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))
        self.assertEqual(reply.chain[0].text, "[图片]")
        self.assertEqual(message.quoted_media_kind, "image")
        self.assertEqual(message.quoted_media_state, "failed")
        self.assertTrue(warn.called)

    def test_quoted_image_download_disabled_is_skipped(self) -> None:
        message = self.build(
            "appmsg_refermsg_image.json",
            FakeClient(),
            download_images=False,
        )
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))
        self.assertEqual(message.quoted_media_kind, "image")
        self.assertEqual(message.quoted_media_state, "skipped")

    def test_quoted_image_thumbnail_only_uses_thumbnail_key(self) -> None:
        # 引用副本只带缩略图字段（cdnthumburl + cdnthumbaeskey）但仍带原图
        # aeskey：必须用缩略图自己的 key，不能拿原图 aeskey 去解缩略图。
        thumb_id = "cd" * 20
        thumb_key = "1b" * 16
        big_key = "0a" * 16
        raw = {
            "id": 30,
            "new_id": 31,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>引用</title><type>57</type>"
                    "<refermsg><type>3</type><svrid>555</svrid><newid>666</newid>"
                    "<chatusr>wxid_other</chatusr><displayname>甲</displayname>"
                    "<content>&lt;msg&gt;&lt;img "
                    f'aeskey="{big_key}" encryver="1" '
                    f'cdnthumbaeskey="{thumb_key}" cdnthumburl="{thumb_id}" '
                    'length="4096" cdnthumblength="512"/&gt;&lt;/msg&gt;</content>'
                    "</refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        spec = parsed.quote.media[0]
        self.assertEqual(spec.file_id, thumb_id)
        self.assertEqual(spec.key, thumb_key)
        self.assertEqual(spec.alt_file_id, "")
        self.assertEqual(spec.alt_key, "")

        client = FakeClient(cdn_payloads={thumb_id: PNG})
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertTrue(any(isinstance(item, Image) for item in reply.chain))
        self.assertEqual(message.quoted_media_state, "fetched")
        self.assertEqual(
            client.calls[0],
            ("cdn", ("image", thumb_id, thumb_key), {"name": ""}),
        )

    def test_quoted_image_exposes_all_candidate_ids(self) -> None:
        message = self.build("appmsg_refermsg_image.json", FakeClient(payloads={"emoji": PNG}))
        assert message is not None
        self.assertEqual(
            message.quoted_message_ids,
            ["3333333333333333333", "4444444444444444444"],
        )

    def test_quoted_image_skips_zero_svrid_for_message_id(self) -> None:
        raw = {
            "id": 32,
            "new_id": 33,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>引用</title><type>57</type>"
                    "<refermsg><type>3</type><svrid>0</svrid><newid>777</newid>"
                    "<chatusr>wxid_other</chatusr><displayname>甲</displayname>"
                    "<content>&lt;msg&gt;&lt;img cdnbigimgurl=\"https://cdn.example.com/q.jpg\""
                    " aeskey=\"0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a\""
                    " length=\"4096\"/&gt;&lt;/msg&gt;</content>"
                    "</refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }
        message = self.build_raw_for_test(raw)
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(str(reply.id), "777")
        self.assertEqual(message.quoted_message_ids, ["777"])
        self.assertEqual(message.reply_to["matched_message_id"], "777")

    def build_raw_for_test(self, raw: dict):
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(FakeClient(payloads={"emoji": PNG})),
            )
        )

    def quoted_image_raw(self, *, refer_extra: str, img: str) -> dict:
        escaped = (
            f"<msg><img {img}/></msg>"
            .replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        return {
            "id": 40,
            "new_id": 41,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg><title>引用</title><type>57</type>"
                    "<refermsg><type>3</type>"
                    f"{refer_extra}"
                    "<displayname>甲</displayname>"
                    f"<content>{escaped}</content>"
                    "</refermsg></appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }

    def test_quoted_image_ids_ignore_zero_placeholders(self) -> None:
        cases = [
            (
                "<svrid>0</svrid><newid>0</newid><new_id>888</new_id>"
                "<chatusr>wxid_other</chatusr>",
                888,
                888,
            ),
            (
                "<svrid>555</svrid><newid>0</newid><new_id>0</new_id>"
                "<chatusr>wxid_other</chatusr>",
                555,
                0,
            ),
            (
                "<svrid>0</svrid><newid>777</newid>"
                "<chatusr>wxid_other</chatusr>",
                777,
                777,
            ),
        ]
        img = (
            'cdnbigimgurl="https://cdn.example.com/q.jpg" '
            'aeskey="0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a0a" length="4096"'
        )
        for refer_extra, expected_message_id, expected_new_id in cases:
            with self.subTest(refer_extra=refer_extra):
                inbound = parse_inbound(
                    self.quoted_image_raw(refer_extra=refer_extra, img=img)
                )
                assert inbound is not None
                parsed = parse_rich_inbound(
                    inbound, self_id="astrbot", self_wxid="wxid_bot"
                )
                assert parsed.quote is not None
                spec = parsed.quote.media[0]
                self.assertEqual(spec.message_id, expected_message_id)
                self.assertEqual(spec.new_id, expected_new_id)

    def test_quoted_image_skips_chatroom_sender_and_uses_inbound_sender(self) -> None:
        thumb_id = "cd" * 20
        thumb_key = "1b" * 16
        raw = self.quoted_image_raw(
            refer_extra="<svrid>777</svrid><fromusr>999@chatroom</fromusr>",
            img=(
                f'cdnthumburl="{thumb_id}" cdnthumbaeskey="{thumb_key}" '
                'length="4096"'
            ),
        )
        inbound = parse_inbound(raw)
        assert inbound is not None
        parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
        assert parsed.quote is not None
        self.assertEqual(parsed.quote.sender_id, "")
        self.assertEqual(parsed.quote.media[0].sender, "")

        client = FakeClient(cdn_fail=True, payloads={"old_image": PNG})
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        self.assertEqual(message.quoted_media_state, "fetched")
        old_calls = [call for call in client.calls if call[0] == "old_image"]
        self.assertEqual(old_calls[0][1], (777, 0, "wxid_sender", 4096))

    def test_quoted_image_message_fallback_retries_as_new_id(self) -> None:
        raw = self.quoted_image_raw(
            refer_extra="<svrid>777</svrid><chatusr>wxid_other</chatusr>",
            img=(
                f'cdnthumburl="{"cd" * 20}" cdnthumbaeskey="{"1b" * 16}" '
                'length="4096"'
            ),
        )
        inbound = parse_inbound(raw)
        assert inbound is not None
        client = _IdentityClient({(0, 777, "wxid_other")}, cdn_fail=True)
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        self.assertEqual(message.quoted_media_state, "fetched")
        old_calls = [call for call in client.calls if call[0] == "old_image"]
        self.assertEqual(
            [call[1][:2] for call in old_calls],
            [(777, 0), (0, 777)],
        )

    def test_quoted_image_message_fallback_retries_alt_sender(self) -> None:
        raw = self.quoted_image_raw(
            refer_extra="<svrid>777</svrid><chatusr>wxid_other</chatusr>",
            img=(
                f'cdnthumburl="{"cd" * 20}" cdnthumbaeskey="{"1b" * 16}" '
                'length="4096"'
            ),
        )
        inbound = parse_inbound(raw)
        assert inbound is not None
        client = _IdentityClient({(777, 0, "wxid_sender")}, cdn_fail=True)
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        self.assertEqual(message.quoted_media_state, "fetched")
        old_calls = [call for call in client.calls if call[0] == "old_image"]
        self.assertEqual(old_calls[0][1], (777, 0, "wxid_other", 4096))
        self.assertEqual(old_calls[1][1], (0, 777, "wxid_other", 4096))
        self.assertEqual(old_calls[2][1], (777, 0, "wxid_sender", 4096))

    def test_quoted_image_message_fallback_stops_on_http_404(self) -> None:
        raw = self.quoted_image_raw(
            refer_extra="<svrid>777</svrid><chatusr>wxid_other</chatusr>",
            img=(
                f'cdnthumburl="{"cd" * 20}" cdnthumbaeskey="{"1b" * 16}" '
                'length="4096"'
            ),
        )
        inbound = parse_inbound(raw)
        assert inbound is not None
        client = _IdentityClient(
            set(),
            cdn_fail=True,
            error=GolemAPIError(404, "HTTP 404: Not Found"),
        )
        message = asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(client),
            )
        )
        assert message is not None
        self.assertEqual(message.quoted_media_state, "failed")
        old_calls = [call for call in client.calls if call[0] == "old_image"]
        self.assertEqual(len(old_calls), 1)

    def test_quoted_text_reports_kind_without_media(self) -> None:
        message = self.build("appmsg_refermsg.json", FakeClient())
        assert message is not None
        self.assertEqual(message.quoted_media_kind, "text")
        self.assertEqual(message.quoted_media_state, "none")
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertFalse(any(isinstance(item, Image) for item in reply.chain))

    def test_quoted_voice_and_file_expose_media_specs(self) -> None:
        cases = {
            "34": (
                '<voicemsg length="1200" voicelength="2500" voiceformat="4"/>',
                "voice",
                "voice",
            ),
            "49": (
                "<appmsg><title>report.pdf</title><type>6</type>"
                "<appattach><filename>report.pdf</filename><fileext>pdf</fileext>"
                "<cdnattachurl>cdn-file-id-placeholder</cdnattachurl>"
                "<aeskey>plain-test-aeskey-placeholder</aeskey>"
                "<totallen>2048</totallen></appattach></appmsg>",
                "file",
                "file",
            ),
        }
        for quoted_type, (body, expected_kind, expected_spec_kind) in cases.items():
            with self.subTest(quoted_type=quoted_type):
                escaped = (
                    body.replace("&", "&amp;")
                    .replace("<", "&lt;")
                    .replace(">", "&gt;")
                )
                raw = {
                    "id": 10,
                    "new_id": 20,
                    "type": 49,
                    "content": {
                        "value": (
                            "wxid_sender:\n<msg><appmsg><title>引用</title><type>57</type>"
                            f"<refermsg><type>{quoted_type}</type><svrid>777</svrid>"
                            "<chatusr>wxid_other</chatusr><displayname>甲</displayname>"
                            f"<content>{escaped}</content></refermsg>"
                            "</appmsg></msg>"
                        )
                    },
                    "sender": {"value": "wxid_sender"},
                    "receiver": {"value": "wxid_bot"},
                }
                inbound = parse_inbound(raw)
                assert inbound is not None
                parsed = parse_rich_inbound(inbound, self_id="astrbot", self_wxid="wxid_bot")
                assert parsed.quote is not None
                self.assertEqual(parsed.quote.media_kind, expected_kind)
                self.assertEqual(len(parsed.quote.media), 1)
                self.assertEqual(parsed.quote.media[0].kind, expected_spec_kind)


class QuotedForwardLookupTests(MediaTestCase):
    """引用转发聊天记录：引用副本为空时只回查适配器自己的转发索引。"""

    FULL_FORWARD_TEXT = (
        "[聊天记录] 群聊的聊天记录\n"
        "- [甲 19:55] 你好\n"
        "- [乙 19:56] [图片]"
    )
    SCOPE = "astrbot:GroupMessage:123@chatroom"

    def quoted_forward_raw(
        self,
        *,
        svrid: str | None = "555",
        newid: str | None = "666",
        new_id: str | None = None,
        inner: str | None = None,
        outer_title: str = "这啥",
    ) -> dict:
        body = inner or (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
            "<recorditem></recorditem></appmsg></msg>"
        )
        escaped = (
            body.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        refer = "<refermsg><type>49</type>"
        if svrid is not None:
            refer += f"<svrid>{svrid}</svrid>"
        if newid is not None:
            refer += f"<newid>{newid}</newid>"
        if new_id is not None:
            refer += f"<new_id>{new_id}</new_id>"
        refer += (
            "<displayname>甲</displayname><chatusr>wxid_sender</chatusr>"
            f"<content>{escaped}</content></refermsg>"
        )
        return {
            "id": 70,
            "new_id": 71,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {
                "value": (
                    "wxid_sender:\n<msg><appmsg>"
                    f"<title>{outer_title}</title><type>57</type>"
                    f"{refer}</appmsg></msg>"
                )
            },
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
        }

    def build_raw(self, raw: dict, **kwargs):
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="astrbot",
                self_wxid="wxid_bot",
                media=self.service(FakeClient()),
                **kwargs,
            )
        )

    def seed_index(self, ids, text: str = "") -> None:
        self.assertTrue(
            self.service(FakeClient()).forward_index.record(
                self.SCOPE,
                list(ids),
                text=text or self.FULL_FORWARD_TEXT,
                images=[],
            )
        )

    def test_quoted_forward_empty_recorditem_uses_own_forward_index(self) -> None:
        self.seed_index(("555", "666"))
        message = self.build_raw(self.quoted_forward_raw())
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(reply.message_str, self.FULL_FORWARD_TEXT)
        self.assertEqual(message.quoted_text, self.FULL_FORWARD_TEXT)
        self.assertEqual(message.ref_msg["text"], self.FULL_FORWARD_TEXT)
        self.assertEqual(message.message_str, "这啥")
        self.assertIn("- [甲 19:55] 你好", reply.message_str)

    def test_quoted_forward_lookup_accepts_new_id_candidate(self) -> None:
        raw = self.quoted_forward_raw(svrid=None, newid=None, new_id="777")
        inbound = parse_inbound(raw)
        assert inbound is not None
        parsed = parse_rich_inbound(
            inbound,
            self_id="astrbot",
            self_wxid="wxid_bot",
        )
        assert parsed.quote is not None
        self.assertTrue(parsed.quote.forward_placeholder)
        self.assertEqual(parsed.quote.lookup_message_ids, ("777",))
        self.assertEqual(parsed.quote.message_id, "777")

        self.seed_index(("777",))
        message = self.build_raw(raw)
        assert message is not None
        self.assertEqual(message.quoted_text, self.FULL_FORWARD_TEXT)

    def test_quoted_forward_index_miss_gives_explicit_notice(self) -> None:
        message = self.build_raw(self.quoted_forward_raw())
        assert message is not None
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        self.assertEqual(
            reply.message_str,
            "[聊天记录] 群聊的聊天记录（转发内容无法展开）",
        )
        self.assertEqual(message.quoted_text, reply.message_str)

    def test_quoted_forward_expired_index_gives_expired_notice(self) -> None:
        # 索引里存在记录但已超过 7 天保留期：提示“已过期”而非模糊占位。
        stale = time.time() - 8 * 24 * 3600
        self.assertTrue(
            self.service(FakeClient()).forward_index.record(
                self.SCOPE,
                ["555", "666"],
                text=self.FULL_FORWARD_TEXT,
                images=[],
                timestamp=stale,
            )
        )
        message = self.build_raw(self.quoted_forward_raw())
        assert message is not None
        self.assertEqual(
            message.quoted_text,
            "[聊天记录] 群聊的聊天记录（转发内容已过期，无法展开）",
        )

    def test_quoted_forward_corrupt_own_index_gives_notice(self) -> None:
        index_dir = self.root / "forward_records"
        index_dir.mkdir(parents=True, exist_ok=True)
        (index_dir / f"{self.SCOPE.encode('utf-8').hex()}.json").write_text(
            "{not json", encoding="utf-8"
        )
        message = self.build_raw(self.quoted_forward_raw())
        assert message is not None
        self.assertEqual(
            message.quoted_text,
            "[聊天记录] 群聊的聊天记录（转发内容无法展开）",
        )

    def test_quoted_forward_render_switch_off_keeps_placeholder(self) -> None:
        self.seed_index(("555", "666"))
        message = self.build_raw(
            self.quoted_forward_raw(),
            forward_record_render=False,
        )
        assert message is not None
        self.assertEqual(message.quoted_text, "[聊天记录] 群聊的聊天记录")

    def test_quoted_forward_with_embedded_items_keeps_item_text(self) -> None:
        inner = (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
            "<recorditem><recordinfo><title>群聊的聊天记录</title>"
            '<datalist count="1"><dataitem datatype="1">'
            "<datadesc>完整条目</datadesc><sourcename>甲</sourcename>"
            "<sourcetime>2026-11-23 19:55:31</sourcetime>"
            "</dataitem></datalist></recordinfo></recorditem>"
            "</appmsg></msg>"
        )
        message = self.build_raw(self.quoted_forward_raw(inner=inner))
        assert message is not None
        self.assertIn("- [甲 19:55] 完整条目", message.quoted_text)

    def test_normal_text_quote_keeps_original_text(self) -> None:
        message = self.build("appmsg_refermsg.json", FakeClient())
        assert message is not None
        self.assertEqual(message.quoted_text, "原话内容")

    def test_quoted_image_is_not_affected_by_forward_lookup(self) -> None:
        client = FakeClient(payloads={"emoji": PNG})
        message = self.build("appmsg_refermsg_image.json", client)
        assert message is not None
        self.assertEqual(message.quoted_media_kind, "image")
        self.assertEqual(message.quoted_media_state, "fetched")
        reply = message.message[0]
        self.assertIsInstance(reply, Reply)
        images = [item for item in reply.chain if isinstance(item, Image)]
        self.assertEqual(len(images), 1)
        self.assertEqual(Path(images[0].path).read_bytes(), PNG)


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


class SavePruneTests(MediaTestCase):
    def test_save_only_forces_prune_when_over_limit(self) -> None:
        service = InboundMediaService(
            FakeClient(),
            adapter_id="test",
            root=self.root,
            cache_max_bytes=4,
            cache_ttl_s=0,
        )
        calls: list[bool] = []
        service.prune = lambda *, force=False: calls.append(force)  # type: ignore[method-assign]
        service._save("images", b"1234", name_hint="a.png", fallback_ext=".png")
        service._save("images", b"x", name_hint="b.png", fallback_ext=".png")
        self.assertEqual(calls, [False, True])

    def test_save_and_prune_run_in_worker_thread_when_materializing(self) -> None:
        service = self.service(FakeClient(payloads={"image": PNG}))
        main_ident = threading.get_ident()
        seen: list[int] = []
        real_save = service._save

        def spy(*args, **kwargs):
            seen.append(threading.get_ident())
            return real_save(*args, **kwargs)

        service._save = spy  # type: ignore[method-assign]
        queue: asyncio.Queue = asyncio.Queue()
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            queue,
        )
        adapter._self_wxid = "wxid_bot"
        adapter.inbound_media = service
        asyncio.run(adapter._handle_inbound(load_fixture("image_message.json")))
        self.assertEqual(queue.qsize(), 1)
        self.assertTrue(seen)
        self.assertTrue(all(ident != main_ident for ident in seen))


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

    def test_forward_record_switch_reaches_media_layer(self) -> None:
        adapter, queue = self.make_adapter(
            self.service(FakeClient()),
            forward_record_render=False,
        )
        asyncio.run(
            adapter._handle_inbound(load_fixture("appmsg_forward_record.json"))
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_message_str(), "[聊天记录] 群聊的聊天记录")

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
