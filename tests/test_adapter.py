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


class StreamGroupContextTests(unittest.TestCase):
    def test_first_message_uses_raw_name_then_display_name_after_prewarm(self) -> None:
        adapter, queue = make_adapter()
        directory = _StreamDirectory()
        adapter.directory = directory

        def raw(new_id: int) -> dict:
            return {
                "id": new_id,
                "new_id": new_id,
                "content": {"value": "你好"},
                "sender": {"value": "wxid_a"},
                "sender_name": {"value": "原始昵称"},
                "receiver": {"value": "123@chatroom"},
                "room_id": "123@chatroom",
                "type": 1,
            }

        async def run() -> None:
            # 首次消息不等后台预热，先用 Core 的原始名字。
            await adapter._handle_stream_raw(raw(41))
            first = queue.get_nowait()
            self.assertEqual(first.get_sender_name(), "原始昵称")
            # 首条消息处理完时后台预热任务甚至还没开始跑（完全不阻塞投递）。
            self.assertEqual(directory.profile_calls, 0)
            await asyncio.sleep(0)
            self.assertEqual(directory.profile_calls, 1)

            directory.gate.set()
            tasks = list(adapter._profile_tasks.values())
            if tasks:
                await asyncio.gather(*tasks)
            await asyncio.sleep(0)

            await adapter._handle_stream_raw(raw(42))
            second = queue.get_nowait()
            self.assertEqual(second.get_sender_id(), "wxid_a")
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
        self.calls: list[tuple[str, str]] = []

    async def group_profile(self, room_id, *, fallback_name="", refresh=False):
        self.calls.append((room_id, fallback_name))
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


if __name__ == "__main__":
    unittest.main()
