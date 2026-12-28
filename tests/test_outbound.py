"""出站消息链：拆分顺序、各组件对应的 HTTP 请求、失败语义。"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sys
import tempfile
import threading
import unittest
import unittest.mock
from email import policy
from email.parser import BytesParser
from pathlib import Path
from urllib.parse import urlparse

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

import aiohttp  # noqa: E402

from astrbot.api.message_components import (  # noqa: E402
    At,
    AtAll,
    File,
    Image,
    Plain,
    Record,
    Reply,
    Video,
)
from astrbot.api.platform import MessageType  # noqa: E402
from astrbot.core.platform.message_session import MessageSession  # noqa: E402

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_client import (  # noqa: E402
    GolemAPIError,
    GolemClient,
    GolemOutcomeUnknownError,
)
from plugins.wechat_golem.golem_members import (  # noqa: E402
    GolemGroupProfile,
    GolemMember,
)
from plugins.wechat_golem.golem_outbound_media import (  # noqa: E402
    IMAGE_MAX_BYTES,
    OutboundMediaError,
    estimate_voice_duration_ms,
    plan_outbound,
    send_outbound_plan,
    sniff_voice_format,
    voice_format_from_name,
)

SUCCESS_BODY = (
    '{"code":0,"message":"success","data":{"list":'
    '[{"id":1,"new_id":2,"client_id":"3","create_time":1700000000}]}}'
)


def mp3_frames(count: int = 2) -> bytes:
    """构造 MPEG1 Layer III、128kbps、44.1kHz 的静音帧。"""
    header = bytes((0xFF, 0xFB, 0x90, 0x00))
    frame_len = 417  # 144 * 128000 / 44100
    return (header + b"\x00" * (frame_len - 4)) * count


class FakeResponse:
    def __init__(self, status: int, body: str) -> None:
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self) -> str:
        return self.body


class FakeSession:
    """记录每次请求；可按路径返回错误状态或抛异常。"""

    closed = False

    def __init__(
        self,
        *,
        statuses: dict[str, int] | None = None,
        raises: dict[str, BaseException] | None = None,
    ) -> None:
        self.statuses = statuses or {}
        self.raises = raises or {}
        self.calls: list[dict] = []

    def request(self, method, url, **kwargs):
        path = urlparse(url).path
        self.calls.append(
            {"method": method, "path": path, "url": url, "kwargs": kwargs}
        )
        if path in self.raises:
            raise self.raises[path]
        return FakeResponse(self.statuses.get(path, 200), SUCCESS_BODY)

    async def close(self) -> None:
        pass

    def paths(self) -> list[str]:
        return [call["path"] for call in self.calls]


def make_client(session: FakeSession) -> GolemClient:
    client = GolemClient(adapter_id="test", token="secret")
    client._session = session
    return client


def parse_multipart(call: dict) -> tuple[dict[str, str], dict[str, tuple[str, bytes]]]:
    """返回 (普通字段, 文件字段 -> (文件名, 内容))。"""
    content_type = call["kwargs"]["headers"]["Content-Type"]
    body = call["kwargs"]["data"]
    raw = (
        f"Content-Type: {content_type}\r\nMIME-Version: 1.0\r\n\r\n".encode()
        + body
    )
    message = BytesParser(policy=policy.default).parsebytes(raw)
    fields: dict[str, str] = {}
    files: dict[str, tuple[str, bytes]] = {}
    for part in message.iter_parts():
        name = part.get_param("name", header="content-disposition")
        filename = part.get_filename()
        payload = part.get_payload(decode=True) or b""
        if filename is not None:
            files[name] = (filename, payload)
        else:
            fields[name] = payload.decode("utf-8")
    return fields, files


def run(coro):
    return asyncio.run(coro)


class PlanTests(unittest.TestCase):
    def test_mixed_chain_order(self) -> None:
        plan = plan_outbound(
            [
                Reply(id="99"),
                Plain("你好"),
                At(qq="wxid_a", name="张三"),
                Image(file="a.png"),
                Record(file="b.mp3"),
                Video(file="c.mp4"),
                File(name="d.txt", file="d.txt"),
                Plain("再见"),
            ],
            is_group=True,
        )
        self.assertEqual(
            [segment.kind for segment in plan.segments],
            ["quote", "image", "voice", "video", "file"],
        )
        quote = plan.segments[0]
        self.assertEqual(quote.text, "你好@张三 再见")
        self.assertEqual(quote.mentions, ("wxid_a",))
        self.assertEqual(quote.refer_id, 99)

    def test_quote_refer_is_looked_up(self) -> None:
        refer = {
            "type": 1,
            "new_id": 99,
            "from_user": "123@chatroom",
            "chat_user": "wxid_a",
            "content": "原话",
            "create_time": 1700000000,
        }
        plan = plan_outbound(
            [Reply(id="99"), Plain("收到")],
            is_group=True,
            refer_lookup=lambda rid: refer if rid == 99 else None,
        )
        self.assertEqual(plan.segments[0].kind, "quote")
        self.assertEqual(plan.segments[0].refer, refer)

    def test_text_merges_at_first_text_position(self) -> None:
        plan = plan_outbound(
            [Plain("前"), Image(file="a.png"), Plain("后")],
            is_group=False,
        )
        self.assertEqual([s.kind for s in plan.segments], ["text", "image"])
        self.assertEqual(plan.segments[0].text, "前后")

    def test_private_at_is_ignored(self) -> None:
        plan = plan_outbound(
            [At(qq="wxid_a", name="张三"), Plain("hi")],
            is_group=False,
        )
        self.assertEqual([s.kind for s in plan.segments], ["text"])
        self.assertEqual(plan.segments[0].text, "hi")
        self.assertEqual(plan.segments[0].mentions, ())

    def test_group_at_all_is_unsupported(self) -> None:
        plan = plan_outbound([AtAll(), Plain("hi")], is_group=True)
        self.assertEqual(plan.segments[0].text, "hi")
        self.assertTrue(any(item.startswith("AtAll") for item in plan.unsupported))

    def test_group_at_platform_id_maps_to_self_wxid(self) -> None:
        plan = plan_outbound(
            [At(qq="test_adapter", name="机器人"), Plain("你好")],
            is_group=True,
            self_id="test_adapter",
            self_wxid="wxid_bot",
        )
        self.assertEqual(plan.segments[0].mentions, ("wxid_bot",))
        self.assertEqual(plan.segments[0].text, "@机器人 你好")
        self.assertEqual(plan.unsupported, [])

    def test_group_at_platform_id_without_wxid_is_dropped(self) -> None:
        plan = plan_outbound(
            [At(qq="test_adapter", name="机器人"), Plain("你好")],
            is_group=True,
            self_id="test_adapter",
        )
        self.assertEqual(plan.segments[0].mentions, ())
        self.assertEqual(plan.segments[0].text, "你好")
        self.assertEqual(plan.unsupported, ["At:self-id-without-wxid"])

    def test_group_at_regular_wxid_is_unchanged(self) -> None:
        plan = plan_outbound(
            [At(qq="wxid_other", name="李四"), Plain("你好")],
            is_group=True,
            self_id="test_adapter",
            self_wxid="wxid_bot",
        )
        self.assertEqual(plan.segments[0].mentions, ("wxid_other",))
        self.assertEqual(plan.segments[0].text, "@李四 你好")

    def test_reply_without_text_attaches_to_image(self) -> None:
        plan = plan_outbound([Reply(id="99"), Image(file="a.png")], is_group=False)
        self.assertEqual([s.kind for s in plan.segments], ["image"])
        self.assertEqual(plan.segments[0].refer_id, 99)

    def test_reply_without_text_and_without_media_is_dropped(self) -> None:
        plan = plan_outbound([Reply(id="99"), File(name="a", file="a.txt")], is_group=False)
        self.assertEqual([s.kind for s in plan.segments], ["file"])
        self.assertIn("Reply:no-content", plan.unsupported)

    def test_reply_with_non_numeric_id_is_unsupported(self) -> None:
        plan = plan_outbound([Reply(id="abc"), Plain("hi")], is_group=False)
        self.assertEqual([s.kind for s in plan.segments], ["text"])
        self.assertIn("Reply:bad-id", plan.unsupported)

    def test_unsupported_component_is_reported(self) -> None:
        plan = plan_outbound([Plain("hi"), object()], is_group=False)
        self.assertEqual([s.kind for s in plan.segments], ["text"])
        self.assertEqual(plan.unsupported, ["object"])

    def test_empty_chain(self) -> None:
        plan = plan_outbound([], is_group=False)
        self.assertTrue(plan.empty)


class MediaHttpTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-outbound-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _write(self, name: str, data: bytes) -> Path:
        path = self.tmp / name
        path.write_bytes(data)
        return path

    def _send(self, chain, *, is_group: bool, session: FakeSession):
        client = make_client(session)
        plan = plan_outbound(chain, is_group=is_group)
        return run(send_outbound_plan(client, "wxid_target", plan))

    def test_image_local_path_uploads_file(self) -> None:
        image = self._write("cat.png", b"\x89PNG\r\n\x1a\nDATA")
        session = FakeSession()
        result = self._send([Image(file=str(image))], is_group=False, session=session)

        self.assertEqual(result.sent, 1)
        self.assertEqual(session.paths(), ["/api/message/image"])
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["receiver"], "wxid_target")
        self.assertEqual(files["file"][0], "cat.png")
        self.assertEqual(files["file"][1], b"\x89PNG\r\n\x1a\nDATA")

    def test_image_url_passes_url(self) -> None:
        session = FakeSession()
        self._send(
            [Image(file="https://example.com/a.jpg")],
            is_group=False,
            session=session,
        )
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["url"], "https://example.com/a.jpg")
        self.assertEqual(files, {})

    def test_image_base64_is_decoded(self) -> None:
        payload = b"binary-image"
        encoded = base64.b64encode(payload).decode()
        session = FakeSession()
        self._send(
            [Image(file=f"base64://{encoded}")],
            is_group=False,
            session=session,
        )
        fields, files = parse_multipart(session.calls[0])
        self.assertNotIn("url", fields)
        self.assertEqual(files["file"][1], payload)

    def test_image_too_large_is_rejected_without_request(self) -> None:
        path = self.tmp / "huge.png"
        with path.open("wb") as handle:
            handle.truncate(IMAGE_MAX_BYTES + 1)
        session = FakeSession()
        client = make_client(session)
        plan = plan_outbound([Image(file=str(path))], is_group=False)
        with self.assertRaises(OutboundMediaError) as ctx:
            run(send_outbound_plan(client, "wxid_target", plan))
        self.assertIn("too large", str(ctx.exception))
        self.assertEqual(session.calls, [])

    def test_voice_mp3_uses_format_2_and_duration(self) -> None:
        voice = self._write("hello.mp3", mp3_frames())
        session = FakeSession()
        self._send([Record(file=str(voice))], is_group=False, session=session)

        self.assertEqual(session.paths(), ["/api/message/voice"])
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["format"], "2")
        self.assertGreater(int(fields["duration"]), 0)
        self.assertEqual(files["file"][0], "hello.mp3")
        self.assertEqual(files["file"][1], mp3_frames())

    def test_voice_url_uses_format_and_url(self) -> None:
        session = FakeSession()
        self._send(
            [Record(file="https://example.com/a.mp3")],
            is_group=False,
            session=session,
        )
        fields, _ = parse_multipart(session.calls[0])
        self.assertEqual(fields["url"], "https://example.com/a.mp3")
        self.assertEqual(fields["format"], "2")
        self.assertEqual(fields["duration"], "1000")

    def test_voice_unsupported_format_fails_clearly(self) -> None:
        voice = self._write("hello.m4a", b"\x00\x00\x00\x18ftypM4A ")
        session = FakeSession()
        client = make_client(session)
        plan = plan_outbound([Record(file=str(voice))], is_group=False)
        with self.assertRaises(OutboundMediaError) as ctx:
            run(send_outbound_plan(client, "wxid_target", plan))
        self.assertIn("unsupported voice format", str(ctx.exception))
        self.assertEqual(session.calls, [])

    def test_video_local_with_cover(self) -> None:
        video = self._write("clip.mp4", b"video-bytes")
        cover = self._write("cover.jpg", b"cover-bytes")
        session = FakeSession()
        self._send(
            [Video(file=str(video), cover=str(cover))],
            is_group=False,
            session=session,
        )

        self.assertEqual(session.paths(), ["/api/message/video"])
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["receiver"], "wxid_target")
        self.assertNotIn("duration", fields)
        self.assertEqual(files["video_file"][1], b"video-bytes")
        self.assertEqual(files["thumb_file"][1], b"cover-bytes")

    def test_file_keeps_display_name(self) -> None:
        path = self._write("report.txt", b"hello")
        session = FakeSession()
        self._send(
            [File(name="报告.txt", file=str(path))],
            is_group=False,
            session=session,
        )
        self.assertEqual(session.paths(), ["/api/message/file"])
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["name"], "报告.txt")
        self.assertEqual(files["file"][1], b"hello")

    def test_file_falls_back_to_url_when_path_missing(self) -> None:
        session = FakeSession()
        self._send(
            [
                File(
                    name="a.txt",
                    file=str(self.tmp / "missing.txt"),
                    url="https://example.com/a.txt",
                )
            ],
            is_group=False,
            session=session,
        )
        fields, files = parse_multipart(session.calls[0])
        self.assertEqual(fields["url"], "https://example.com/a.txt")
        self.assertEqual(fields["name"], "a.txt")
        self.assertEqual(files, {})

    def test_reply_media_keeps_refer_id_only(self) -> None:
        image = self._write("a.png", b"img")
        session = FakeSession()
        client = make_client(session)
        refer = {
            "type": 1,
            "new_id": 99,
            "from_user": "wxid_target",
            "chat_user": "wxid_a",
            "content": "原话",
            "create_time": 1700000000,
        }
        plan = plan_outbound(
            [Reply(id="99"), Image(file=str(image))],
            is_group=False,
            refer_lookup=lambda rid: refer,
        )
        run(send_outbound_plan(client, "wxid_target", plan))
        fields, _ = parse_multipart(session.calls[0])
        self.assertEqual(fields.get("refer_id"), "99")
        # 图片/视频接口是否校验 refer 对象尚未确认，当前只传 refer_id。
        self.assertNotIn("refer", fields)

    def test_resolve_media_runs_in_worker_thread(self) -> None:
        import plugins.wechat_golem.golem_outbound_media as outbound_media

        image = self._write("thread.png", b"img")
        session = FakeSession()
        main_ident = threading.get_ident()
        seen: list[int] = []
        real = outbound_media.resolve_media

        def spy(*args, **kwargs):
            seen.append(threading.get_ident())
            return real(*args, **kwargs)

        with unittest.mock.patch.object(outbound_media, "resolve_media", side_effect=spy):
            self._send([Image(file=str(image))], is_group=False, session=session)
        self.assertTrue(seen)
        self.assertTrue(all(ident != main_ident for ident in seen))

    def test_quote_is_json_and_replaces_text(self) -> None:
        session = FakeSession()
        self._send(
            [Reply(id="1234567890123456789"), Plain("收到")],
            is_group=False,
            session=session,
        )
        self.assertEqual(session.paths(), ["/api/message/quote"])
        payload = session.calls[0]["kwargs"]["json"]
        self.assertEqual(
            payload,
            {
                "receiver": "wxid_target",
                "content": "收到",
                "refer_id": 1234567890123456789,
            },
        )

    def test_quote_sends_refer_when_available(self) -> None:
        session = FakeSession()
        refer = {
            "type": 1,
            "new_id": 1234567890123456789,
            "from_user": "123@chatroom",
            "chat_user": "wxid_a",
            "content": "原话",
            "create_time": 1700000000,
        }
        client = make_client(session)
        plan = plan_outbound(
            [Reply(id="1234567890123456789"), Plain("收到")],
            is_group=False,
            refer_lookup=lambda rid: refer,
        )
        run(send_outbound_plan(client, "wxid_target", plan))
        self.assertEqual(session.paths(), ["/api/message/quote"])
        payload = session.calls[0]["kwargs"]["json"]
        self.assertEqual(payload["refer"], refer)
        self.assertEqual(payload["refer_id"], 1234567890123456789)

    def test_quote_failure_falls_back_to_text(self) -> None:
        session = FakeSession(
            raises={"/api/message/quote": GolemAPIError(-1, "type为必填字段")}
        )
        client = make_client(session)
        plan = plan_outbound(
            [Reply(id="1234567890123456789"), Plain("收到")],
            is_group=False,
        )
        result = run(send_outbound_plan(client, "wxid_target", plan))
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.failed, 0)
        self.assertEqual(
            session.paths(),
            ["/api/message/quote", "/api/message/text"],
        )
        self.assertEqual(session.calls[1]["kwargs"]["json"]["content"], "收到")

    def test_group_at_goes_into_text_and_remind(self) -> None:
        session = FakeSession()
        self._send(
            [At(qq="wxid_a", name="张三"), Plain(" 你好")],
            is_group=True,
            session=session,
        )
        self.assertEqual(session.paths(), ["/api/message/text"])
        payload = session.calls[0]["kwargs"]["json"]
        self.assertEqual(payload["content"], "@张三  你好")
        self.assertEqual(payload["remind"], "wxid_a")

    def test_mixed_chain_http_order(self) -> None:
        image = self._write("a.png", b"img")
        voice = self._write("b.mp3", mp3_frames())
        video = self._write("c.mp4", b"vid")
        document = self._write("d.txt", b"doc")
        session = FakeSession()
        self._send(
            [
                Reply(id="99"),
                Plain("看这个"),
                At(qq="wxid_a", name="张三"),
                Image(file=str(image)),
                Record(file=str(voice)),
                Video(file=str(video)),
                File(name="d.txt", file=str(document)),
            ],
            is_group=True,
            session=session,
        )
        self.assertEqual(
            session.paths(),
            [
                "/api/message/quote",
                "/api/message/image",
                "/api/message/voice",
                "/api/message/video",
                "/api/message/file",
            ],
        )
        self.assertEqual(
            session.calls[0]["kwargs"]["json"]["content"],
            "看这个@张三 ",
        )


class FailureSemanticsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-outbound-")
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_outcome_unknown_does_not_retry_and_later_segments_still_send(self) -> None:
        image = self.tmp / "a.png"
        image.write_bytes(b"img")
        session = FakeSession(statuses={"/api/message/image": 500})
        client = make_client(session)
        plan = plan_outbound([Image(file=str(image)), Plain("说明")], is_group=False)

        result = run(send_outbound_plan(client, "wxid_target", plan))

        self.assertEqual(result.sent, 1)
        self.assertEqual(result.failed, 1)
        self.assertIsInstance(result.errors[0], GolemOutcomeUnknownError)
        self.assertEqual(
            session.paths(),
            ["/api/message/image", "/api/message/text"],
        )

    def test_all_segments_failed_raises_first_error(self) -> None:
        image = self.tmp / "a.png"
        image.write_bytes(b"img")
        session = FakeSession(statuses={"/api/message/image": 500})
        client = make_client(session)
        plan = plan_outbound([Image(file=str(image))], is_group=False)
        with self.assertRaises(GolemOutcomeUnknownError):
            run(send_outbound_plan(client, "wxid_target", plan))
        self.assertEqual(session.paths(), ["/api/message/image"])

    def test_timeout_is_outcome_unknown_and_not_retried(self) -> None:
        image = self.tmp / "a.png"
        image.write_bytes(b"img")
        session = FakeSession(
            raises={"/api/message/image": asyncio.TimeoutError()}
        )
        client = make_client(session)
        plan = plan_outbound([Image(file=str(image))], is_group=False)
        with self.assertRaises(GolemOutcomeUnknownError):
            run(send_outbound_plan(client, "wxid_target", plan))
        self.assertEqual(session.paths(), ["/api/message/image"])

    def test_missing_local_file_is_reported_and_chain_continues(self) -> None:
        session = FakeSession()
        client = make_client(session)
        plan = plan_outbound(
            [Image(file=str(self.tmp / "missing.png")), Plain("还在")],
            is_group=False,
        )
        result = run(send_outbound_plan(client, "wxid_target", plan))
        self.assertEqual(result.sent, 1)
        self.assertEqual(result.failed, 1)
        self.assertIsInstance(result.errors[0], OutboundMediaError)
        self.assertEqual(session.paths(), ["/api/message/text"])


class VoiceHelpersTests(unittest.TestCase):
    def test_sniff_formats(self) -> None:
        self.assertEqual(sniff_voice_format(b"#!AMR\n\x00"), 0)
        self.assertEqual(sniff_voice_format(b"\x02#!SILK_V3"), 4)
        self.assertEqual(sniff_voice_format(b"Speex   data"), 1)
        self.assertEqual(
            sniff_voice_format(b"RIFF\x00\x00\x00\x00WAVEfmt "),
            3,
        )
        self.assertEqual(sniff_voice_format(mp3_frames(1)), 2)
        self.assertIsNone(sniff_voice_format(b"m4a?"))
        # AAC ADTS（0xFFF1）不能因为 0xFF 同步字被误判成 MP3。
        self.assertIsNone(sniff_voice_format(b"\xff\xf1\x50\x80\x00\x1f\xfc"))

    def test_extension_formats(self) -> None:
        self.assertEqual(voice_format_from_name("a.MP3"), 2)
        self.assertEqual(voice_format_from_name("a.amr"), 0)
        self.assertEqual(voice_format_from_name("a.spx"), 1)
        self.assertEqual(voice_format_from_name("a.wav"), 3)
        self.assertEqual(voice_format_from_name("a.silk"), 4)
        self.assertIsNone(voice_format_from_name("a.m4a"))

    def test_mp3_duration_estimate(self) -> None:
        duration = estimate_voice_duration_ms(mp3_frames(2), 2)
        self.assertGreaterEqual(duration, 45)
        self.assertLessEqual(duration, 60)

    def test_unknown_duration_falls_back_to_one_second(self) -> None:
        self.assertEqual(estimate_voice_duration_ms(b"junk", 4), 1000)


class AdapterWiringTests(unittest.TestCase):
    def test_text_only_chain_still_uses_text_endpoint(self) -> None:
        session = FakeSession()
        client = make_client(session)
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            asyncio.Queue(),
        )
        adapter.client = client
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.FRIEND_MESSAGE,
            session_id="wxid_target",
        )

        run(adapter.send_by_session(message_session, _chain([Plain("你好")])))

        self.assertEqual(session.paths(), ["/api/message/text"])
        self.assertEqual(
            session.calls[0]["kwargs"]["json"],
            {"content": "你好", "receiver": "wxid_target", "remind": ""},
        )

    def test_image_chain_uses_image_endpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "a.png"
            path.write_bytes(b"img")
            session = FakeSession()
            adapter = GolemPlatformAdapter(
                {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
                {},
                asyncio.Queue(),
            )
            adapter.client = make_client(session)
            message_session = MessageSession(
                platform_name="test_adapter",
                message_type=MessageType.FRIEND_MESSAGE,
                session_id="wxid_target",
            )

            run(
                adapter.send_by_session(
                    message_session,
                    _chain([Plain("图："), Image(file=str(path))]),
                )
            )

        self.assertEqual(
            session.paths(),
            ["/api/message/text", "/api/message/image"],
        )

    def test_group_at_without_name_is_filled_from_member_catalog(self) -> None:
        session = FakeSession()
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            asyncio.Queue(),
        )
        adapter.client = make_client(session)

        class _Directory:
            def cached_profile(self, room_id):
                return GolemGroupProfile(
                    room_id=room_id,
                    members={"wxid_a": "群名片甲"},
                    member_details={
                        "wxid_a": GolemMember(
                            "wxid_a",
                            nickname="甲昵称",
                            display_name="群名片甲",
                        )
                    },
                )

            def stats(self) -> dict:
                return {}

        adapter.directory = _Directory()
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.GROUP_MESSAGE,
            session_id="123@chatroom",
        )

        run(
            adapter.send_by_session(
                message_session,
                _chain([At(qq="wxid_a"), Plain("你好")]),
            )
        )

        self.assertEqual(
            session.calls[0]["kwargs"]["json"],
            {
                "content": "@群名片甲 你好",
                "receiver": "123@chatroom",
                "remind": "wxid_a",
            },
        )

    def test_group_at_without_name_and_unknown_member_keeps_remind_only(self) -> None:
        session = FakeSession()
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            asyncio.Queue(),
        )
        adapter.client = make_client(session)

        class _Directory:
            def cached_profile(self, room_id):
                return GolemGroupProfile(room_id=room_id)

            def stats(self) -> dict:
                return {}

        adapter.directory = _Directory()
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.GROUP_MESSAGE,
            session_id="123@chatroom",
        )

        run(
            adapter.send_by_session(
                message_session,
                _chain([At(qq="wxid_x"), Plain("你好")]),
            )
        )

        self.assertEqual(
            session.calls[0]["kwargs"]["json"],
            {
                "content": "你好",
                "receiver": "123@chatroom",
                "remind": "wxid_x",
            },
        )


    def test_inbound_ref_cached_under_core_and_new_id(self) -> None:
        session = FakeSession()
        adapter = GolemPlatformAdapter(
            {"id": "test_adapter", "base_url": "http://127.0.0.1:1", "token": ""},
            {},
            asyncio.Queue(),
        )
        adapter.client = make_client(session)
        raw = {
            "id": 111,
            "new_id": 222,
            "content": {"value": "原话"},
            "sender": {"value": "wxid_a"},
            "receiver": {"value": "123@chatroom"},
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "create_time": 1700000000,
            "type": 1,
        }
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.FRIEND_MESSAGE,
            session_id="wxid_target",
        )

        async def flow() -> None:
            await adapter._handle_inbound(raw)
            await adapter.send_by_session(
                message_session, _chain([Reply(id="111"), Plain("收到")])
            )

        run(flow())
        self.assertEqual(set(adapter._inbound_refs), {"111", "222"})
        self.assertEqual(session.paths(), ["/api/message/quote"])
        payload = session.calls[0]["kwargs"]["json"]
        self.assertEqual(payload["content"], "收到")
        self.assertEqual(payload["refer_id"], 111)
        refer = payload["refer"]
        self.assertEqual(refer["new_id"], 222)
        self.assertEqual(refer["from_user"], "123@chatroom")
        self.assertEqual(refer["chat_user"], "wxid_a")


def _chain(components):
    from astrbot.api.event import MessageChain

    return MessageChain(chain=list(components))


if __name__ == "__main__":
    unittest.main()
