"""适配器层的最小单测：自己消息过滤 + 事件转换（不连网络）。"""

from __future__ import annotations

import asyncio
import json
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

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.api.message_components import Poke  # noqa: E402
from astrbot.api.platform import (  # noqa: E402
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
)
from astrbot.core.config import AstrBotConfig  # noqa: E402

from plugins.wechat_golem.golem_adapter import (  # noqa: E402
    WECHAT_GOLEM_CONFIG_METADATA,
    WECHAT_GOLEM_DEFAULT_CONFIG,
    GolemPlatformAdapter,
)
from plugins.wechat_golem.golem_event import GolemMessageEvent  # noqa: E402
from plugins.wechat_golem.golem_mapper import SENDER_PLACEHOLDER  # noqa: E402
from plugins.wechat_golem.golem_members import (  # noqa: E402
    GolemGroupProfile,
    GolemMember,
)


def make_adapter() -> tuple[GolemPlatformAdapter, asyncio.Queue]:
    queue: asyncio.Queue = asyncio.Queue()
    adapter = GolemPlatformAdapter(
        {
            "id": "test_adapter",
            "base_url": "http://127.0.0.1:1",
            "token": "",
        },
        {},
        queue,
    )
    return adapter, queue


class OwnMessageFilterTests(unittest.TestCase):
    def test_own_private_message_is_skipped(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_self"
        adapter._handle_raw(
            {
                "id": 1,
                "new_id": 2,
                "content": {"value": "hello"},
                "sender": {"value": "wxid_self"},
                "receiver": {"value": "wxid_self"},
                "type": 1,
            }
        )
        self.assertTrue(queue.empty())

    def test_own_group_message_is_skipped(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_self"
        adapter._handle_raw(
            {
                "id": 3,
                "new_id": 4,
                "content": {"value": "wxid_self:\n你好"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            }
        )
        self.assertTrue(queue.empty())

    def test_other_sender_is_committed(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_self"
        adapter._handle_raw(
            {
                "id": 5,
                "new_id": 6,
                "content": {"value": "你好"},
                "sender": {"value": "wxid_other"},
                "receiver": {"value": "wxid_self"},
                "type": 1,
            }
        )
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_other")
        self.assertEqual(event.get_message_type(), MessageType.FRIEND_MESSAGE)
        self.assertEqual(event.get_message_str(), "你好")

    def test_group_message_session_is_group_id(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 7,
                "new_id": 8,
                "content": {"value": "wxid_other:\n/help"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "room_name": "测试群",
                "type": 1,
            }
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_message_type(), MessageType.GROUP_MESSAGE)
        self.assertEqual(event.get_session_id(), "123@chatroom")
        self.assertEqual(event.get_group_id(), "123@chatroom")
        self.assertEqual(event.message_obj.group.group_name, "测试群")

    def test_group_alias_prefix_without_members_is_name_only(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 21,
                "new_id": 22,
                "content": {"value": "zhangsan:\n测试消息"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            }
        )
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_message_type(), MessageType.GROUP_MESSAGE)
        self.assertEqual(event.get_session_id(), "123@chatroom")
        self.assertEqual(event.get_sender_id(), "")
        self.assertEqual(event.get_sender_name(), "zhangsan")
        self.assertEqual(event.get_message_str(), "测试消息")

    def test_group_alias_prefix_with_members_resolves_sender(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 23,
                "new_id": 24,
                "content": {"value": "zhangsan:\n测试消息"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            },
            members={"zhangsan": "张三"},
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "zhangsan")
        self.assertEqual(event.get_sender_name(), "张三")
        self.assertEqual(event.get_message_str(), "测试消息")

    def test_group_name_from_contact_detail(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 25,
                "new_id": 26,
                "content": {"value": "wxid_other:\n你好"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            },
            group_name="测试群甲",
        )
        event = queue.get_nowait()
        self.assertEqual(
            event.message_obj.group.group_name,
            "测试群甲",
        )

    def test_non_text_is_dropped(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 9,
                "new_id": 10,
                "content": {"value": "<msg><img /></msg>"},
                "sender": {"value": "wxid_other"},
                "receiver": {"value": "wxid_self"},
                "type": 3,
            }
        )
        self.assertTrue(queue.empty())


    def test_group_message_with_member_catalog_uses_display_name(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 31,
                "new_id": 32,
                "content": {"value": "你好"},
                "sender": {"value": "wxid_a"},
                "sender_name": {"value": "原始昵称"},
                "receiver": {"value": "123@chatroom"},
                "room_id": "123@chatroom",
                "type": 1,
            },
            member_catalog={
                "wxid_a": GolemMember(
                    "wxid_a",
                    nickname="原始昵称",
                    display_name="群名片甲",
                )
            },
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_a")
        self.assertEqual(event.get_sender_name(), "群名片甲")


class StartupSelfGuardTests(unittest.TestCase):
    """启动窗口自消息兜底：探测完成前缓存，完成后按 self_wxid/回执决定。"""

    @staticmethod
    def _raw(new_id: int, sender: str, content: str = "你好") -> dict:
        return {
            "id": new_id,
            "new_id": new_id,
            "content": {"value": content},
            "sender": {"value": sender},
            "receiver": {"value": "wxid_friend"},
            "type": 1,
        }

    def test_buffers_until_probe_then_drops_own_echo(self) -> None:
        adapter, queue = make_adapter()
        adapter._startup_gate_active = True

        async def run() -> None:
            await adapter._handle_inbound(self._raw(101, "wxid_self"))
            await adapter._handle_inbound(self._raw(102, "wxid_other"))
            # 探测完成前不投递，全部先缓存，避免把自己回显当成入站。
            self.assertTrue(queue.empty())
            self.assertEqual(len(adapter._startup_buffer), 2)
            adapter._self_wxid = "wxid_self"
            await adapter._flush_startup_buffer(reason="probe")

        asyncio.run(run())
        # 探测完成后只补投真实入站消息，自己的回显被丢弃。
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_other")
        self.assertEqual(event.get_message_str(), "你好")
        self.assertEqual(adapter._startup_buffer, [])

    def test_receipt_echo_is_dropped_before_probe(self) -> None:
        adapter, queue = make_adapter()
        adapter._startup_gate_active = True
        adapter._receipts["123"] = {"client_id": "c", "create_time": 0}

        async def run() -> None:
            await adapter._handle_inbound(self._raw(123, "wxid_x"))
            self.assertTrue(queue.empty())
            self.assertEqual(adapter._startup_buffer, [])

        asyncio.run(run())

    def test_timeout_flush_delivers_everything_without_loss(self) -> None:
        adapter, queue = make_adapter()
        adapter._startup_gate_active = True

        async def run() -> None:
            await adapter._handle_inbound(self._raw(201, "wxid_self"))
            await adapter._handle_inbound(self._raw(202, "wxid_other"))
            self.assertTrue(queue.empty())
            # 探测超时仍拿不到 wxid：宁可放行缓存消息，也不能漏消息。
            await adapter._flush_startup_buffer(reason="timeout")

        asyncio.run(run())
        self.assertEqual(queue.qsize(), 2)

    def test_buffer_overflow_flushes_early_without_loss(self) -> None:
        adapter, queue = make_adapter()
        adapter._startup_gate_active = True

        async def run() -> None:
            with unittest.mock.patch(
                "plugins.wechat_golem.golem_adapter.MAX_STARTUP_BUFFER", 1
            ):
                await adapter._handle_inbound(self._raw(301, "wxid_a"))
                # 第二条触发溢出：立即把已缓存的也放行，不再继续积压。
                await adapter._handle_inbound(self._raw(302, "wxid_b"))
            self.assertEqual(queue.qsize(), 2)

        asyncio.run(run())

    def test_guard_inactive_keeps_immediate_delivery(self) -> None:
        adapter, queue = make_adapter()

        async def run() -> None:
            await adapter._handle_inbound(self._raw(401, "wxid_other"))

        asyncio.run(run())
        self.assertEqual(queue.qsize(), 1)


class _StreamDirectory:
    def __init__(self) -> None:
        self.profile = GolemGroupProfile(room_id="123@chatroom", name="测试群")
        self.refresh_pending = True
        self.gate = asyncio.Event()
        self.profile_calls = 0

    def cached_profile(self, room_id):
        return self.profile

    def needs_refresh(self, room_id):
        return self.refresh_pending

    async def group_profile(self, room_id, *, fallback_name="", refresh=False):
        self.profile_calls += 1
        await self.gate.wait()
        self.profile = GolemGroupProfile(
            room_id=room_id,
            name="测试群",
            members={"wxid_a": "群名片甲"},
            member_details={
                "wxid_a": GolemMember(
                    "wxid_a",
                    nickname="原始昵称",
                    display_name="群名片甲",
                )
            },
        )
        self.refresh_pending = False
        return self.profile

    def stats(self) -> dict:
        return {"rooms": 1}


class _StaleStreamDirectory(_StreamDirectory):
    def __init__(self) -> None:
        super().__init__()
        self.profile = GolemGroupProfile(
            room_id="123@chatroom",
            name="旧群名",
            members={"wxid_a": "旧群名片"},
            member_details={
                "wxid_a": GolemMember(
                    "wxid_a",
                    nickname="原始昵称",
                    display_name="旧群名片",
                )
            },
        )
        self.refresh_pending = True


class _FailingStreamDirectory:
    def __init__(self) -> None:
        self.profile_calls = 0

    def cached_profile(self, room_id):
        return GolemGroupProfile(room_id=room_id)

    def needs_refresh(self, room_id):
        return True

    async def group_profile(self, room_id, *, fallback_name="", refresh=False):
        self.profile_calls += 1
        raise RuntimeError("core down")

    def stats(self) -> dict:
        return {"rooms": 0}


def _stream_group_raw(new_id: int, *, sender_name: str = "") -> dict:
    raw = {
        "id": new_id,
        "new_id": new_id,
        "content": {"value": "你好"},
        "sender": {"value": "wxid_a"},
        "receiver": {"value": "123@chatroom"},
        "room_id": "123@chatroom",
        "type": 1,
    }
    if sender_name:
        raw["sender_name"] = {"value": sender_name}
    return raw


class StreamGroupContextTests(unittest.TestCase):
    def test_cold_start_waits_for_profile_then_uses_display_name(self) -> None:
        adapter, queue = make_adapter()
        directory = _StreamDirectory()
        adapter.directory = directory

        async def run() -> None:
            directory.gate.set()
            await adapter._handle_stream_raw(
                _stream_group_raw(41, sender_name="原始昵称")
            )

        asyncio.run(run())
        self.assertEqual(directory.profile_calls, 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_a")
        self.assertEqual(event.get_sender_name(), "群名片甲")
        self.assertEqual(event.message_obj.group.group_name, "测试群")

    def test_cold_start_timeout_degrades_and_reuses_single_flight_task(self) -> None:
        adapter, queue = make_adapter()
        directory = _StreamDirectory()
        adapter.directory = directory
        adapter.cold_profile_wait_timeout_s = 0.05

        async def run() -> None:
            loop = asyncio.get_running_loop()
            started = loop.time()
            await adapter._handle_stream_raw(_stream_group_raw(41))
            elapsed = loop.time() - started
            self.assertLess(elapsed, 1.0)
            first = queue.get_nowait()
            self.assertEqual(first.get_sender_id(), "wxid_a")
            self.assertEqual(first.get_sender_name(), SENDER_PLACEHOLDER)

            # 第二条消息复用仍在进行的刷新任务，不重复请求 golem-core。
            adapter.cold_profile_wait_timeout_s = 0.01
            await adapter._handle_stream_raw(_stream_group_raw(42))
            self.assertEqual(directory.profile_calls, 1)
            second = queue.get_nowait()
            self.assertEqual(second.get_sender_name(), SENDER_PLACEHOLDER)

            # 任务仍在后台运行，放行后清理。
            directory.gate.set()
            await adapter._cancel_profile_tasks()

        asyncio.run(run())

    def test_cold_start_failure_degrades_to_placeholder(self) -> None:
        adapter, queue = make_adapter()
        directory = _FailingStreamDirectory()
        adapter.directory = directory

        async def run() -> None:
            await adapter._handle_stream_raw(_stream_group_raw(51))

        asyncio.run(run())
        self.assertEqual(directory.profile_calls, 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_a")
        self.assertEqual(event.get_sender_name(), SENDER_PLACEHOLDER)

    def test_cold_start_single_flight_for_concurrent_messages(self) -> None:
        adapter, queue = make_adapter()
        directory = _StreamDirectory()
        adapter.directory = directory

        async def run() -> None:
            first = asyncio.create_task(
                adapter._handle_stream_raw(_stream_group_raw(61, sender_name="原始昵称"))
            )
            second = asyncio.create_task(
                adapter._handle_stream_raw(_stream_group_raw(62, sender_name="原始昵称"))
            )
            await asyncio.sleep(0.02)
            self.assertEqual(directory.profile_calls, 1)
            directory.gate.set()
            await asyncio.gather(first, second)

        asyncio.run(run())
        self.assertEqual(directory.profile_calls, 1)
        events = [queue.get_nowait() for _ in range(queue.qsize())]
        self.assertEqual(len(events), 2)
        self.assertEqual({event.get_sender_name() for event in events}, {"群名片甲"})

    def test_stale_profile_does_not_block_and_refreshes_in_background(self) -> None:
        adapter, queue = make_adapter()
        directory = _StaleStreamDirectory()
        adapter.directory = directory

        async def run() -> None:
            await asyncio.wait_for(
                adapter._handle_stream_raw(
                    _stream_group_raw(71, sender_name="原始昵称")
                ),
                timeout=0.5,
            )
            first = queue.get_nowait()
            # 有 stale 目录时立即用旧群名片，不等待后台刷新。
            self.assertEqual(first.get_sender_name(), "旧群名片")
            await asyncio.sleep(0)
            self.assertEqual(directory.profile_calls, 1)
            self.assertTrue(adapter._profile_tasks)

            directory.gate.set()
            await asyncio.gather(*adapter._profile_tasks.values())
            await asyncio.sleep(0)

            await adapter._handle_stream_raw(
                _stream_group_raw(72, sender_name="原始昵称")
            )
            second = queue.get_nowait()
            self.assertEqual(second.get_sender_name(), "群名片甲")
            self.assertEqual(second.message_obj.group.group_name, "测试群")

        asyncio.run(run())


class InboundRecallTests(unittest.TestCase):
    def test_group_recall_is_committed_as_notice(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 1,
                "new_id": 2,
                "type": 10002,
                "room_id": "123@chatroom",
                "sender": {"value": "wxid_zhangsan"},
                "receiver": {"value": "wxid_bot"},
                "create_time": 1700000001,
                "content": {
                    "value": '<sysmsg type="revokemsg"><revokemsg>'
                    "<newmsgid>998877</newmsgid>"
                    '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg>'
                    "</revokemsg></sysmsg>"
                },
            }
        )
        self.assertEqual(queue.qsize(), 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_message_type(), MessageType.GROUP_MESSAGE)
        self.assertEqual(event.get_session_id(), "123@chatroom")
        self.assertEqual(event.get_message_str(), "")
        self.assertEqual(event.message_obj.message, [])
        notice = event.get_recall_notice()
        self.assertIsNotNone(notice)
        self.assertEqual(notice["target_message_id"], "998877")

    def test_private_self_recall_uses_receiver_session(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_bot"
        adapter._handle_raw(
            {
                "id": 3,
                "new_id": 4,
                "type": 10002,
                "sender": {"value": "wxid_bot"},
                "receiver": {"value": "wxid_friend"},
                "content": {
                    "value": '<sysmsg type="revokemsg"><revokemsg>'
                    "<newmsgid>1234</newmsgid>"
                    "<replacemsg><![CDATA[你撤回了一条消息]]></replacemsg>"
                    "</revokemsg></sysmsg>"
                },
            }
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_message_type(), MessageType.FRIEND_MESSAGE)
        self.assertEqual(event.get_session_id(), "wxid_friend")
        self.assertEqual(event.get_recall_notice()["target_message_id"], "1234")

    def test_group_recall_operator_comes_from_content_prefix(self) -> None:
        # 合成形状：sender 是房间号，撤回人在正文前缀里。
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 7,
                "new_id": 8,
                "type": 10002,
                "sender": {"value": "123456789@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "content": {
                    "value": "wxid_sender:\n"
                    '<sysmsg type="revokemsg"><revokemsg>'
                    "<newmsgid>787860526736000041</newmsgid>"
                    '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg>'
                    "</revokemsg></sysmsg>"
                },
            }
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_sender")
        self.assertEqual(event.get_session_id(), "123456789@chatroom")
        marker = event.message_obj.raw_message["golem_event"]
        self.assertEqual(marker["operator_id"], "wxid_sender")
        self.assertEqual(marker["target_message_id"], "787860526736000041")

    def test_group_recall_alias_uses_members_table(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 9,
                "new_id": 10,
                "type": 10002,
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "content": {
                    "value": "张三:\n"
                    '<sysmsg type="revokemsg"><revokemsg>'
                    "<newmsgid>42</newmsgid>"
                    "<replacemsg><![CDATA[撤回了一条消息]]></replacemsg>"
                    "</revokemsg></sysmsg>"
                },
            },
            members={"wxid_alias": "张三"},
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_id(), "wxid_alias")
        self.assertEqual(event.get_session_id(), "123@chatroom")

    def test_revoke_without_target_id_is_dropped(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(
            {
                "id": 5,
                "new_id": 6,
                "type": 10002,
                "sender": {"value": "wxid_a"},
                "receiver": {"value": "wxid_b"},
                "content": {
                    "value": '<sysmsg type="revokemsg"><revokemsg></revokemsg></sysmsg>'
                },
            }
        )
        self.assertTrue(queue.empty())


class _StubDirectory:
    def __init__(self, profile: GolemGroupProfile) -> None:
        self.profile = profile
        self.calls: list[tuple[str, str, bool]] = []

    async def group_profile(self, room_id, *, fallback_name="", refresh=False):
        self.calls.append((room_id, fallback_name, refresh))
        return self.profile

    def stats(self) -> dict:
        return {"rooms": 1}


class GetGroupTests(unittest.TestCase):
    def test_get_group_returns_profile_fields(self) -> None:
        adapter, _ = make_adapter()
        adapter.directory = _StubDirectory(
            GolemGroupProfile(
                room_id="123@chatroom",
                name="群资料名",
                member_count=2,
                announcement="公告",
                members={"wxid_a": "阿甲", "wxid_b": "乙"},
            )
        )
        group = asyncio.run(adapter.get_group("123@chatroom"))
        self.assertIsInstance(group, Group)
        self.assertEqual(group.group_id, "123@chatroom")
        self.assertEqual(group.group_name, "群资料名")
        self.assertEqual(group.member_count, 2)
        self.assertEqual(
            [(member.user_id, member.nickname) for member in group.members],
            [("wxid_a", "阿甲"), ("wxid_b", "乙")],
        )

    def test_get_group_falls_back_to_cached_inbound_name(self) -> None:
        adapter, _ = make_adapter()
        adapter._remember_group_name("123@chatroom", "入站群名")
        adapter.directory = _StubDirectory(GolemGroupProfile(room_id="123@chatroom"))
        group = asyncio.run(adapter.get_group("123@chatroom"))
        self.assertEqual(group.group_name, "入站群名")
        self.assertIsNone(group.members)

    def test_get_group_without_id_returns_none(self) -> None:
        adapter, _ = make_adapter()
        self.assertIsNone(asyncio.run(adapter.get_group("  ")))

    def test_get_group_forwards_refresh_flag(self) -> None:
        adapter, _ = make_adapter()
        directory = _StubDirectory(
            GolemGroupProfile(room_id="123@chatroom", members={"wxid_a": "阿甲"})
        )
        adapter.directory = directory

        asyncio.run(adapter.get_group("123@chatroom"))
        asyncio.run(adapter.get_group("123@chatroom", refresh=True))
        asyncio.run(adapter.get_group("123@chatroom", refresh=False))

        self.assertEqual(
            [call[2] for call in directory.calls],
            [False, True, False],
        )


class _FakeHost:
    def __init__(self) -> None:
        self.pats: list[tuple[str, str]] = []

    async def pat(self, receiver, target) -> None:
        self.pats.append((receiver, target))


async def _noop_metric(**kwargs) -> None:
    return None


class PokeEventTests(unittest.TestCase):
    def _event(self, adapter: GolemPlatformAdapter, session: str) -> GolemMessageEvent:
        message = AstrBotMessage()
        message.self_id = "test_adapter"
        message.type = MessageType.GROUP_MESSAGE
        message.group = Group(group_id=session)
        message.session_id = session
        message.message_id = "m1"
        message.sender = MessageMember(user_id="wxid_a", nickname="A")
        message.message = [Poke(id="wxid_a")]
        message.message_str = ""
        message.raw_message = {}
        message.timestamp = 0
        return GolemMessageEvent(
            message_str="",
            message_obj=message,
            platform_meta=adapter.meta(),
            session_id=session,
            platform=adapter,
        )

    def test_poke_component_is_sent_through_pat(self) -> None:
        adapter, _ = make_adapter()
        adapter.host = _FakeHost()
        event = self._event(adapter, "123@chatroom")

        async def run() -> None:
            # 基类 send 会用 create_task 后台上报 Metric；测试里替换掉，
            # 避免事件循环关闭后留下未完成任务。
            with unittest.mock.patch(
                "astrbot.core.platform.astr_message_event.Metric.upload",
                new=_noop_metric,
            ):
                await event.send(MessageChain([Poke(id="wxid_a")]))
                await asyncio.sleep(0)

        asyncio.run(run())
        self.assertEqual(adapter.host.pats, [("123@chatroom", "wxid_a")])

    def test_pat_platform_id_maps_to_self_wxid(self) -> None:
        adapter, _ = make_adapter()
        adapter.host = _FakeHost()
        adapter._self_wxid = "wxid_bot"

        asyncio.run(adapter.send_pat("123@chatroom", "test_adapter"))

        self.assertEqual(adapter.host.pats, [("123@chatroom", "wxid_bot")])

    def test_pat_platform_id_without_wxid_is_skipped(self) -> None:
        adapter, _ = make_adapter()
        adapter.host = _FakeHost()

        asyncio.run(adapter.send_pat("123@chatroom", "test_adapter"))

        self.assertEqual(adapter.host.pats, [])

    def test_pat_regular_wxid_is_unchanged(self) -> None:
        adapter, _ = make_adapter()
        adapter.host = _FakeHost()
        adapter._self_wxid = "wxid_bot"

        asyncio.run(adapter.send_pat("123@chatroom", "wxid_other"))

        self.assertEqual(adapter.host.pats, [("123@chatroom", "wxid_other")])


class PlatformConfigTests(unittest.TestCase):
    def test_metadata_and_default_config_have_same_keys(self) -> None:
        # 注册装饰器会往 default_config_tmpl 里补 type/enable/id。
        injected = {"type", "enable", "id"}
        self.assertEqual(
            set(WECHAT_GOLEM_CONFIG_METADATA),
            set(WECHAT_GOLEM_DEFAULT_CONFIG) - injected,
        )

    def test_every_metadata_item_has_chinese_description(self) -> None:
        for key, item in WECHAT_GOLEM_CONFIG_METADATA.items():
            with self.subTest(key=key):
                description = item.get("description", "")
                self.assertTrue(description.strip())
                self.assertTrue(
                    any("一" <= char <= "鿿" for char in description),
                    f"{key} description is not Chinese",
                )
                if "default" in item:
                    self.assertEqual(
                        item["default"],
                        WECHAT_GOLEM_DEFAULT_CONFIG[key],
                        f"{key} default mismatch",
                    )
                self.assertIn(
                    item["type"],
                    {"string", "text", "int", "float", "bool", "list", "dict", "file"},
                )

    def test_voice_transcribe_switch_defaults_on(self) -> None:
        self.assertTrue(WECHAT_GOLEM_CONFIG_METADATA["transcribe_voice"]["default"])
        self.assertTrue(WECHAT_GOLEM_DEFAULT_CONFIG["transcribe_voice"])

    def test_media_switches_and_cache_defaults(self) -> None:
        for key in (
            "download_images",
            "download_voice",
            "download_video",
            "download_files",
        ):
            self.assertTrue(WECHAT_GOLEM_CONFIG_METADATA[key]["default"])
            self.assertTrue(WECHAT_GOLEM_DEFAULT_CONFIG[key])
        self.assertEqual(WECHAT_GOLEM_CONFIG_METADATA["media_cache_mb"]["default"], 200)
        self.assertEqual(WECHAT_GOLEM_DEFAULT_CONFIG["media_cache_mb"], 200)

    def test_forward_record_defaults_on_with_item_limit(self) -> None:
        self.assertTrue(
            WECHAT_GOLEM_CONFIG_METADATA["forward_record_render"]["default"]
        )
        self.assertTrue(WECHAT_GOLEM_DEFAULT_CONFIG["forward_record_render"])
        self.assertEqual(
            WECHAT_GOLEM_CONFIG_METADATA["forward_record_max_items"]["default"],
            50,
        )
        self.assertEqual(
            WECHAT_GOLEM_DEFAULT_CONFIG["forward_record_max_items"], 50
        )

    def test_conf_schema_parses_with_astrbot(self) -> None:
        schema_path = PLUGIN_ROOT / "_conf_schema.json"
        schema = json.loads(schema_path.read_text(encoding="utf-8"))
        self.assertEqual(set(schema), set(WECHAT_GOLEM_CONFIG_METADATA))

        workdir = tempfile.mkdtemp(prefix="astrbot-golem-schema-")
        config = AstrBotConfig(
            config_path=os.path.join(workdir, "plugin_config.json"),
            schema=schema,
        )
        for key, item in schema.items():
            with self.subTest(key=key):
                self.assertIn(key, config)
                if "default" in item:
                    self.assertEqual(config[key], item["default"])




class _FakeStreamClient:
    """run() 测试替身：按顺序产出原始消息，不连网络。"""

    def __init__(self, raw_messages) -> None:
        self.raw_messages = list(raw_messages)
        self.closed = False

    async def stream_messages(self):
        for item in self.raw_messages:
            yield item

    async def get_login_status(self):
        from types import SimpleNamespace

        return SimpleNamespace(username="", online=False)

    async def close(self) -> None:
        self.closed = True


class RunLoopResilienceTests(unittest.TestCase):
    def test_single_bad_message_does_not_stop_stream_loop(self) -> None:
        adapter, _ = make_adapter()
        client = _FakeStreamClient([{"n": 1}, {"n": 2}, {"n": 3}])
        adapter.client = client
        processed: list[int] = []

        async def handler(raw: dict) -> None:
            processed.append(raw["n"])
            if raw["n"] == 2:
                raise RuntimeError("bad message")

        adapter._handle_stream_raw = handler  # type: ignore[method-assign]
        asyncio.run(adapter.run())
        self.assertEqual(processed, [1, 2, 3])
        self.assertTrue(client.closed)


class _LoginStatus:
    def __init__(self, username: str, online: bool = True) -> None:
        self.username = username
        self.online = online


class _LoginClient:
    def __init__(self, statuses: list[_LoginStatus]) -> None:
        self.statuses = statuses
        self.calls = 0
        self.closed = False

    async def get_login_status(self):
        index = min(self.calls, len(self.statuses) - 1)
        self.calls += 1
        return self.statuses[index]

    async def close(self) -> None:
        self.closed = True


class AccountProbeTests(unittest.TestCase):
    def test_probe_updates_self_wxid_when_account_changes(self) -> None:
        adapter, _ = make_adapter()
        adapter.client = _LoginClient(
            [_LoginStatus("wxid_a"), _LoginStatus("wxid_b")]
        )
        adapter._probe_done = True
        asyncio.run(adapter._probe_account_once())
        self.assertEqual(adapter._self_wxid, "wxid_a")
        asyncio.run(adapter._probe_account_once())
        self.assertEqual(adapter._self_wxid, "wxid_b")

    def test_loop_keeps_probing_after_wxid_is_known(self) -> None:
        adapter, _ = make_adapter()
        adapter.client = _LoginClient(
            [_LoginStatus("wxid_a"), _LoginStatus("wxid_b")]
        )
        adapter._self_wxid = "wxid_a"
        adapter._probe_done = True
        adapter.account_probe_interval_s = 0.01

        async def run() -> None:
            task = asyncio.create_task(adapter._refresh_account_loop())
            try:
                for _ in range(150):
                    if adapter._self_wxid == "wxid_b":
                        break
                    await asyncio.sleep(0.01)
            finally:
                adapter._shutdown_event.set()
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        asyncio.run(run())
        self.assertEqual(adapter._self_wxid, "wxid_b")
        self.assertGreaterEqual(adapter.client.calls, 2)


class ParseOnceTests(unittest.TestCase):
    def test_stream_raw_parses_private_message_once(self) -> None:
        import plugins.wechat_golem.golem_adapter as adapter_module

        adapter, queue = make_adapter()
        raw = {
            "id": 501,
            "new_id": 502,
            "content": {"value": "你好"},
            "sender": {"value": "wxid_other"},
            "receiver": {"value": "wxid_bot"},
            "type": 1,
        }
        with unittest.mock.patch.object(
            adapter_module,
            "parse_inbound",
            wraps=adapter_module.parse_inbound,
        ) as spy:
            asyncio.run(adapter._handle_stream_raw(raw))
            self.assertEqual(spy.call_count, 1)
        self.assertEqual(queue.qsize(), 1)

    def test_stream_raw_parses_group_message_once_with_member_context(self) -> None:
        import plugins.wechat_golem.golem_adapter as adapter_module

        adapter, queue = make_adapter()
        raw = {
            "id": 511,
            "new_id": 512,
            "content": {"value": "zhangsan:\n群消息"},
            "sender": {"value": "123@chatroom"},
            "receiver": {"value": "wxid_bot"},
            "type": 1,
        }
        member = GolemMember("wxid_a", nickname="原始昵称", display_name="群名片甲")
        with unittest.mock.patch.object(
            adapter,
            "_group_context",
            return_value=("测试群", {"zhangsan": "张三"}, {"wxid_a": member}),
        ):
            with unittest.mock.patch.object(
                adapter_module,
                "parse_inbound",
                wraps=adapter_module.parse_inbound,
            ) as spy:
                asyncio.run(adapter._handle_stream_raw(raw))
                self.assertEqual(spy.call_count, 1)
        event = queue.get_nowait()
        self.assertEqual(event.get_session_id(), "123@chatroom")
        self.assertEqual(event.get_sender_id(), "zhangsan")
        self.assertEqual(event.get_sender_name(), "张三")
        self.assertEqual(event.get_message_str(), "群消息")


class TerminateTests(unittest.TestCase):
    def test_terminate_awaits_cancelled_account_task(self) -> None:
        adapter, _ = make_adapter()

        class _ClosableClient:
            closed = False

            async def close(self) -> None:
                self.closed = True

        client = _ClosableClient()
        adapter.client = client  # type: ignore[assignment]

        async def run():
            cancelled = asyncio.Event()

            async def sleeper() -> None:
                try:
                    await asyncio.sleep(3600)
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            task = asyncio.create_task(sleeper())
            await asyncio.sleep(0)
            adapter._account_task = task
            await adapter.terminate()
            return task, cancelled

        task, cancelled = asyncio.run(run())
        self.assertTrue(task.cancelled())
        self.assertTrue(cancelled.is_set())
        self.assertTrue(client.closed)
        self.assertIsNone(adapter._account_task)


if __name__ == "__main__":
    unittest.main()
