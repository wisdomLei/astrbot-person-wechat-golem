"""golem_client 的协议解析与错误语义单测（不连接真实 Core）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

# 导入 astrbot 会在 ASTRBOT_ROOT/data 下建运行时目录；测试时放到临时目录，
# 避免污染仓库。
os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

PLUGIN_ROOT = Path(__file__).resolve().parents[1]
if str(PLUGIN_ROOT) not in sys.path:
    sys.path.insert(0, str(PLUGIN_ROOT))

import aiohttp  # noqa: E402

from golem_client import (  # noqa: E402
    SSE_SOCK_READ_TIMEOUT_S,
    GolemAPIError,
    GolemClient,
    GolemError,
    GolemNotLoggedInError,
    GolemOutcomeUnknownError,
    check_envelope,
    decode_buffer,
    extract_sync_messages,
    iter_sse_payloads,
    message_dedupe_key,
    parse_login_status,
    parse_receipt,
    read_response_body,
    _sse_timeout,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


class ResponseBodyTests(unittest.TestCase):
    """下载正文必须读尽 EOF，并按 Content-Length 拦截短包。"""

    class FakeContent:
        def __init__(self, chunks: list[bytes]) -> None:
            self.chunks = list(chunks)

        async def read(self, _size: int) -> bytes:
            if not self.chunks:
                return b""
            return self.chunks.pop(0)

    class FakeResponse:
        def __init__(
            self,
            chunks: list[bytes],
            *,
            content_length: int | None = None,
            headers: dict[str, str] | None = None,
        ) -> None:
            self.content = ResponseBodyTests.FakeContent(chunks)
            self.content_length = content_length
            self.headers = headers or {}

    def test_reads_all_chunks_to_eof(self) -> None:
        response = self.FakeResponse([b"abc", b"def", b""])
        data = asyncio.run(read_response_body(response, 1024))
        self.assertEqual(data, b"abcdef")

    def test_matches_content_length(self) -> None:
        response = self.FakeResponse([b"abc", b"def"], content_length=6)
        self.assertEqual(asyncio.run(read_response_body(response, 1024)), b"abcdef")

    def test_short_body_raises(self) -> None:
        response = self.FakeResponse([b"abc"], content_length=6)
        with self.assertRaises(GolemAPIError) as ctx:
            asyncio.run(read_response_body(response, 1024))
        self.assertIn("incomplete media download", str(ctx.exception))
        self.assertIn("3 of 6", str(ctx.exception))

    def test_content_length_from_header(self) -> None:
        response = self.FakeResponse(
            [b"abc"], headers={"Content-Length": "9"}
        )
        with self.assertRaises(GolemAPIError):
            asyncio.run(read_response_body(response, 1024))

    def test_oversized_body_raises(self) -> None:
        response = self.FakeResponse([b"abc", b"def"])
        with self.assertRaises(GolemAPIError):
            asyncio.run(read_response_body(response, 5))

    def test_oversized_content_length_raises_before_read(self) -> None:
        response = self.FakeResponse([], content_length=99)
        with self.assertRaises(GolemAPIError):
            asyncio.run(read_response_body(response, 5))


class EnvelopeTests(unittest.TestCase):
    def test_success_returns_data(self) -> None:
        data = check_envelope({"code": 0, "message": "success", "data": {"a": 1}})
        self.assertEqual(data, {"a": 1})

    def test_code_minus_one_not_logged_in(self) -> None:
        for message in ("没登录呢~", "未登录", "please login: not logged in"):
            with self.subTest(message=message):
                with self.assertRaises(GolemNotLoggedInError):
                    check_envelope({"code": -1, "message": message})

    def test_code_minus_one_validation_is_not_not_logged_in(self) -> None:
        with self.assertRaises(GolemAPIError) as ctx:
            check_envelope({"code": -1, "message": "refer_id为必填字段"})
        self.assertNotIsInstance(ctx.exception, GolemNotLoggedInError)
        self.assertEqual(ctx.exception.code, -1)

    def test_other_codes_are_api_errors(self) -> None:
        with self.assertRaises(GolemAPIError) as ctx:
            check_envelope({"code": -22, "message": "被对方拒收"})
        self.assertEqual(ctx.exception.code, -22)


class SyncPayloadTests(unittest.TestCase):
    def test_nested_new_message(self) -> None:
        raw = json.loads(
            (FIXTURES / "sync_nested_message.json").read_text(encoding="utf-8")
        )
        messages = extract_sync_messages(raw)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["new_id"], 99)
        self.assertEqual(messages[0]["content"]["value"], "@机器人 天气 北京")

    def test_event_wrapper(self) -> None:
        payload = {
            "type": "sync::new_message",
            "data": {
                "id": 1,
                "new_id": 2,
                "content": {"value": "hi"},
                "type": 1,
            },
        }
        messages = extract_sync_messages(payload)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["new_id"], 2)

    def test_sync_error_raises(self) -> None:
        with self.assertRaises(GolemNotLoggedInError):
            extract_sync_messages({"code": -1, "message": "未登录"})

    def test_multiline_sse(self) -> None:
        # 与 relaybot core/client_test.go 的 TestEventStreamMultiline 同形。
        lines = [
            "event: message\n",
            'data: {"code":0,"data":{"new_message":\n',
            'data: {"id":1,"content":"hi","create_time":1700000000}}}\n',
            "\n",
        ]
        payloads = iter_sse_payloads(lines)
        self.assertEqual(len(payloads), 1)
        messages = extract_sync_messages(payloads[0])
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["id"], 1)

    def test_heartbeat_and_metadata_are_ignored(self) -> None:
        lines = [": ping\n", "id: 7\n", "retry: 1000\n", "\n", "data: {\"id\":1}\n\n"]
        payloads = iter_sse_payloads(lines)
        self.assertEqual(payloads, ['{"id":1}'])


class ReceiptTests(unittest.TestCase):
    def test_list_receipt(self) -> None:
        receipt = parse_receipt(
            {"list": [{"id": 7, "new_id": 8, "client_id": "9", "create_time": 1700000000}]}
        )
        self.assertEqual(receipt.core_id, 7)
        self.assertEqual(receipt.new_id, 8)
        self.assertEqual(receipt.client_id, "9")
        self.assertEqual(receipt.create_time, 1_700_000_000)

    def test_camel_case_receipt(self) -> None:
        receipt = parse_receipt({"newId": 8, "clientId": 9})
        self.assertEqual(receipt.new_id, 8)
        self.assertEqual(receipt.client_id, "9")

    def test_empty_receipt(self) -> None:
        self.assertEqual(parse_receipt(None).new_id, 0)


class MediaDecodeTests(unittest.TestCase):
    def test_decode_buffer_from_int_list(self) -> None:
        self.assertEqual(decode_buffer([72, 105, 33.0]), b"Hi!")

    def test_decode_buffer_from_base64(self) -> None:
        self.assertEqual(decode_buffer("SGkh"), b"Hi!")

    def test_decode_buffer_rejects_invalid_byte(self) -> None:
        with self.assertRaises(GolemError):
            decode_buffer([300])

    def test_transcribe_voice_empty_on_minus_104(self) -> None:
        client = GolemClient(adapter_id="test", token="secret")

        async def fake_request(*args, **kwargs):
            raise GolemAPIError(-104, "协议响应异常：未识别到文字")

        client._request_json = fake_request  # type: ignore[method-assign]

        async def run() -> str:
            return await client.transcribe_voice(1, 2, 100, 4)

        self.assertEqual(asyncio.run(run()), "")

    def test_transcribe_voice_returns_text(self) -> None:
        client = GolemClient(adapter_id="test", token="secret")

        async def fake_request(*args, **kwargs):
            return "  识别结果  "

        client._request_json = fake_request  # type: ignore[method-assign]

        async def run() -> str:
            return await client.transcribe_voice(1, 2, 100, 4)

        self.assertEqual(asyncio.run(run()), "识别结果")

    def test_voice_download_requires_size(self) -> None:
        client = GolemClient(adapter_id="test", token="secret")

        async def run() -> None:
            with self.assertRaises(GolemAPIError):
                await client.download_voice(1, 2, 0)

        asyncio.run(run())


class LoginStatusTests(unittest.TestCase):
    def test_online_string(self) -> None:
        status = parse_login_status("online")
        self.assertTrue(status.online)

    def test_online_object_with_status_text(self) -> None:
        status = parse_login_status({"status": "在线", "username": "wxid_test"})
        self.assertTrue(status.online)
        self.assertEqual(status.username, "wxid_test")

    def test_online_object_with_nested_user(self) -> None:
        status = parse_login_status(
            {
                "status": "在线",
                "user": {"username": "wxid_test", "nickname": "机器人"},
            }
        )
        self.assertTrue(status.online)
        self.assertEqual(status.username, "wxid_test")

    def test_not_logged_in_object(self) -> None:
        status = parse_login_status({"status": "未登录"})
        self.assertFalse(status.online)

    def test_offline_string(self) -> None:
        self.assertFalse(parse_login_status("offline").online)


class DedupeTests(unittest.TestCase):
    def test_prefers_new_id(self) -> None:
        self.assertEqual(message_dedupe_key({"id": 1, "new_id": 2}), "2")

    def test_falls_back_to_hash(self) -> None:
        key = message_dedupe_key({"content": "hi"})
        self.assertTrue(key.startswith("raw:"))


class _RaisingSession:
    closed = False

    def request(self, *args, **kwargs):
        raise aiohttp.ClientConnectionError("boom")

    async def close(self) -> None:
        self.closed = True


class _FakeResponse:
    def __init__(self, status: int) -> None:
        self.status = status

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self) -> str:
        return "server error"


class _StatusSession:
    closed = False

    def __init__(self, status: int) -> None:
        self.status = status

    def request(self, *args, **kwargs):
        return _FakeResponse(self.status)

    async def close(self) -> None:
        self.closed = True


class OutcomeUnknownTests(unittest.TestCase):
    def _client(self, session) -> GolemClient:
        client = GolemClient(adapter_id="test", token="secret")
        client._session = session
        return client

    def test_network_error_on_send_is_outcome_unknown(self) -> None:
        client = self._client(_RaisingSession())

        async def run() -> None:
            with self.assertRaises(GolemOutcomeUnknownError):
                await client.send_text("wxid_a", "hello")
            await client.close()

        asyncio.run(run())

    def test_http_500_on_send_is_outcome_unknown(self) -> None:
        client = self._client(_StatusSession(500))

        async def run() -> None:
            with self.assertRaises(GolemOutcomeUnknownError):
                await client.send_text("wxid_a", "hello")
            await client.close()

        asyncio.run(run())

    def test_network_error_on_typing_is_retryable(self) -> None:
        client = self._client(_RaisingSession())

        async def run() -> None:
            with self.assertRaises(GolemError) as ctx:
                await client.start_typing("wxid_a")
            self.assertNotIsInstance(ctx.exception, GolemOutcomeUnknownError)
            await client.close()

        asyncio.run(run())


class _OkResponse:
    status = 200

    def __init__(self, body: str) -> None:
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self) -> str:
        return self.body


class _RecordingSession:
    closed = False

    def __init__(self, body: str) -> None:
        self.body = body
        self.calls: list[tuple[str, str, dict]] = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        return _OkResponse(self.body)

    async def close(self) -> None:
        self.closed = True


class ContractTests(unittest.TestCase):
    def test_send_text_payload_and_bearer(self) -> None:
        body = (
            '{"code":0,"message":"success","data":{"list":'
            '[{"id":7,"new_id":8,"client_id":"9","create_time":1700000000}]}}'
        )
        session = _RecordingSession(body)
        client = GolemClient(adapter_id="test", token="secret")
        client._session = session

        async def run() -> None:
            receipt = await client.send_text("room@chatroom", "hello", ["wxid_a"])
            self.assertEqual(receipt.new_id, 8)
            await client.close()

        asyncio.run(run())
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/message/text"))
        self.assertEqual(
            kwargs["json"],
            {"content": "hello", "receiver": "room@chatroom", "remind": "wxid_a"},
        )
        self.assertEqual(
            kwargs["headers"]["Authorization"],
            "Bearer secret",
        )

    def test_typing_uses_query_receiver(self) -> None:
        session = _RecordingSession('{"code":0,"message":"success","data":{}}')
        client = GolemClient(adapter_id="test", token="secret")
        client._session = session

        async def run() -> None:
            await client.start_typing("wxid_a")
            await client.stop_typing("wxid_a")
            await client.close()

        asyncio.run(run())
        self.assertEqual(len(session.calls), 2)
        for call, path in zip(
            session.calls,
            ("/api/message/start", "/api/message/stop"),
            strict=True,
        ):
            method, url, kwargs = call
            self.assertEqual(method, "POST")
            self.assertTrue(url.endswith(path))
            self.assertEqual(kwargs["params"], {"receiver": "wxid_a"})

    def test_contact_detail_shape_and_path(self) -> None:
        body = (
            '{"code":0,"message":"success","data":{"contact_count":1,'
            '"contact_list":[{"username":{"value":"123@chatroom"},'
            '"nickname":{"value":"测试群"},"remark":{},'
            '"members":{"count":2,"list":['
            '{"username":"zhangsan","nickname":"张三"},'
            '{"username":"wxid_a","nickname":"昵称A","display_name":"群名片A"}]}}]}}'
        )
        session = _RecordingSession(body)
        client = GolemClient(adapter_id="test", token="secret")
        client._session = session

        async def run():
            contacts = await client.get_contact_details(["123@chatroom"])
            await client.close()
            return contacts

        contacts = asyncio.run(run())
        self.assertEqual(contacts["123@chatroom"]["nickname"], "测试群")
        self.assertEqual(
            contacts["123@chatroom"]["members"],
            {"zhangsan": "张三", "wxid_a": "群名片A"},
        )
        method, url, kwargs = session.calls[0]
        self.assertEqual(method, "POST")
        self.assertTrue(url.endswith("/api/contact/detail"))
        self.assertEqual(kwargs["json"], ["123@chatroom"])

    def test_no_token_means_no_authorization_header(self) -> None:
        session = _RecordingSession('{"code":0,"message":"success","data":{}}')
        client = GolemClient(adapter_id="test", token="")
        client._session = session

        async def run() -> None:
            await client.start_typing("wxid_a")
            await client.close()

        asyncio.run(run())
        _, _, kwargs = session.calls[0]
        self.assertNotIn("Authorization", kwargs["headers"])


class SseTimeoutTests(unittest.TestCase):
    def test_sse_timeout_widens_sock_read_without_total_limit(self) -> None:
        timeout = _sse_timeout(15.0)
        self.assertIsNone(timeout.total)
        self.assertEqual(timeout.sock_read, SSE_SOCK_READ_TIMEOUT_S)
        self.assertGreaterEqual(SSE_SOCK_READ_TIMEOUT_S, 300.0)


if __name__ == "__main__":
    unittest.main()
