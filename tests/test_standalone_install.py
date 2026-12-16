"""单独安装 wechat_golem（无 message_archive / 无 memory_person）的降级测试。

覆盖：目录全部不存在、目录存在但为空/损坏、权限/写入失败、转发索引落到
适配器自己的 plugin_data/wechat_golem/forward_records、不误建
plugin_data/message_archive/，以及核心收发、撤回通知、引用转发回查。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path
from urllib.parse import urlparse

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from astrbot.api.event import MessageChain  # noqa: E402
from astrbot.api.message_components import Plain  # noqa: E402
from astrbot.api.platform import MessageType  # noqa: E402
from astrbot.core.platform.message_session import MessageSession  # noqa: E402

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_forward_images import ForwardImageIndex  # noqa: E402
from plugins.wechat_golem.golem_inbound_media import (  # noqa: E402
    InboundMediaService,
    build_rich_message,
)
from plugins.wechat_golem.golem_mapper import parse_inbound  # noqa: E402
from plugins.wechat_golem.golem_recall import (  # noqa: E402
    archive_forward_records_root,
    archive_messages_root,
    legacy_forward_records_root,
    lookup_message_record,
    lookup_recalled_message,
    memory_messages_root,
    message_roots,
    scope_dir_name,
)

NOW = datetime(2026, 5, 1, 12, 0, 0)
DAY = "2026-05-01"
SCOPE = "test_adapter:GroupMessage:123@chatroom"
TARGET_ID = "9001"

GROUP_RECALL_RAW = {
    "content": {
        "value": '<sysmsg type="revokemsg"><revokemsg>'
        "<session>123@chatroom</session><newmsgid>998877</newmsgid>"
        '<replacemsg><![CDATA["某甲" 撤回了一条消息]]></replacemsg>'
        "</revokemsg></sysmsg>"
    },
    "create_time": 1777600801,
    "id": 1,
    "new_id": 2,
    "room_id": "123@chatroom",
    "receiver": {"value": "wxid_bot"},
    "sender": {"value": "wxid_zhangsan"},
    "type": 10002,
}

SUCCESS_BODY = (
    '{"code":0,"message":"success","data":{"list":'
    '[{"id":1,"new_id":2,"client_id":"3","create_time":1700000000}]}}'
)


class _FakeResponse:
    def __init__(self, status: int = 200, body: str = SUCCESS_BODY) -> None:
        self.status = status
        self.body = body

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def text(self) -> str:
        return self.body


class _FakeSession:
    closed = False

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def request(self, method, url, **kwargs):
        self.calls.append(
            {"method": method, "path": urlparse(url).path, "kwargs": kwargs}
        )
        return _FakeResponse()

    async def close(self) -> None:
        pass


class _IsolatedRootTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="golem-standalone-")
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.old_root = os.environ.get("ASTRBOT_ROOT")
        os.environ["ASTRBOT_ROOT"] = str(self.base)

    def tearDown(self) -> None:
        if self.old_root is None:
            os.environ.pop("ASTRBOT_ROOT", None)
        else:
            os.environ["ASTRBOT_ROOT"] = self.old_root

    def plugin_data(self, name: str) -> Path:
        return self.base / "data" / "plugin_data" / name

    def assert_no_foreign_plugin_dirs(self) -> None:
        self.assertFalse(self.plugin_data("message_archive").exists())
        self.assertFalse(self.plugin_data("memory_person").exists())


class StandaloneArchiveLookupTests(_IsolatedRootTestCase):
    def test_missing_archive_and_memory_dirs_degrade_to_none(self) -> None:
        self.assert_no_foreign_plugin_dirs()
        self.assertEqual(message_roots(), [])
        self.assertIsNone(archive_messages_root())
        self.assertIsNone(memory_messages_root())
        self.assertIsNone(archive_forward_records_root())
        self.assertIsNone(lookup_recalled_message(TARGET_ID, SCOPE, now=NOW))
        self.assertIsNone(
            lookup_message_record((TARGET_ID, "other"), SCOPE, now=NOW)
        )
        # 查询本身也不应该替其它插件建目录。
        self.assert_no_foreign_plugin_dirs()

    def test_empty_or_corrupt_archive_and_memory_files_degrade(self) -> None:
        archive_messages = self.plugin_data("message_archive") / "messages"
        scope_dir = archive_messages / scope_dir_name(SCOPE)
        scope_dir.mkdir(parents=True)
        (scope_dir / f"{DAY}.jsonl").write_bytes(
            b"\xff\xfe not json\n" + b"[]\n" + b"{broken\n"
        )
        memory_messages = (
            self.plugin_data("memory_person") / "memory" / "messages"
        )
        memory_messages.mkdir(parents=True)
        (memory_messages / "empty.jsonl").write_text("", encoding="utf-8")

        self.assertEqual(archive_messages_root().resolve(), archive_messages.resolve())
        self.assertEqual(
            memory_messages_root().resolve(), memory_messages.resolve()
        )
        self.assertIsNone(lookup_recalled_message(TARGET_ID, SCOPE, now=NOW))
        self.assertIsNone(lookup_message_record(TARGET_ID, SCOPE, now=NOW))

    def test_corrupt_plugin_config_is_ignored(self) -> None:
        config_dir = self.base / "data" / "config"
        config_dir.mkdir(parents=True)
        (config_dir / "message_archive_config.json").write_text(
            "{broken json", encoding="utf-8"
        )
        (config_dir / "memory_person_config.json").write_bytes(b"\xff\xfe")
        # 未安装插件（数据目录不存在）时，坏配置也只是回到独立模式。
        self.assertIsNone(archive_messages_root())
        self.assertIsNone(memory_messages_root())
        self.assertIsNone(archive_forward_records_root())

    def test_lookup_permission_error_returns_none(self) -> None:
        scope_dir = (
            self.plugin_data("message_archive") / "messages" / scope_dir_name(SCOPE)
        )
        scope_dir.mkdir(parents=True)
        day_file = scope_dir / f"{DAY}.jsonl"
        day_file.write_text(
            json.dumps({"message_id": TARGET_ID, "text": "原文"}) + "\n",
            encoding="utf-8",
        )
        real_open = Path.open

        def guarded_open(path, *args, **kwargs):
            if Path(path) == day_file:
                raise PermissionError("denied")
            return real_open(path, *args, **kwargs)

        with unittest.mock.patch.object(Path, "open", guarded_open):
            self.assertIsNone(lookup_recalled_message(TARGET_ID, SCOPE, now=NOW))

    def test_legacy_memory_person_is_read_when_present(self) -> None:
        legacy = self.plugin_data("memory_person") / "messages"
        scope_dir = legacy / scope_dir_name(SCOPE)
        scope_dir.mkdir(parents=True)
        (scope_dir / f"{DAY}.jsonl").write_text(
            json.dumps(
                {
                    "message_id": TARGET_ID,
                    "sender_id": "wxid_zhangsan",
                    "sender_name": "合成昵称",
                    "text": "旧副本原文",
                    "types": ["text"],
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )
        origin = lookup_recalled_message(TARGET_ID, SCOPE, now=NOW)
        assert origin is not None
        self.assertEqual(origin["recalled_text"], "旧副本原文")
        self.assertEqual(origin["recalled_source"], "memory_person")


class StandaloneForwardIndexTests(_IsolatedRootTestCase):
    def make_service(self) -> InboundMediaService:
        return InboundMediaService(
            object(),
            adapter_id="test_adapter",
            cache_max_bytes=1024 * 1024,
            cache_ttl_s=3600,
        )

    def test_standalone_forward_index_uses_own_directory(self) -> None:
        legacy_root = legacy_forward_records_root()
        assert legacy_root is not None
        service = self.make_service()
        self.assertIsNone(archive_forward_records_root())
        self.assertEqual(service.forward_index.root.resolve(), legacy_root.resolve())
        self.assertEqual(service.forward_index.fallback_roots, [])
        self.assertTrue(
            service.forward_index.record(
                SCOPE,
                ["2019", "1019"],
                text="[聊天记录] 标题\n- [甲] 你好",
                images=[],
            )
        )
        self.assertTrue(
            (legacy_root / f"{scope_dir_name(SCOPE)}.json").is_file()
        )
        self.assert_no_foreign_plugin_dirs()
        hit = service.forward_index.lookup(["1019"], SCOPE)
        assert hit is not None
        self.assertIn("你好", hit.text)

    def test_corrupt_forward_index_degrades_and_is_rewritten(self) -> None:
        legacy_root = legacy_forward_records_root()
        assert legacy_root is not None
        legacy_root.mkdir(parents=True)
        bad = legacy_root / f"{scope_dir_name(SCOPE)}.json"
        bad.write_text("{not json", encoding="utf-8")
        service = self.make_service()
        self.assertIsNone(service.forward_index.lookup(["2019"], SCOPE))
        self.assertTrue(
            service.forward_index.record(SCOPE, ["2019"], text="新记录", images=[])
        )
        hit = service.forward_index.lookup(["2019"], SCOPE)
        assert hit is not None
        self.assertEqual(hit.text, "新记录")
        self.assert_no_foreign_plugin_dirs()

    def test_unwritable_forward_index_returns_false_without_raising(self) -> None:
        blocked = self.base / "blocked"
        blocked.write_text("not a directory", encoding="utf-8")
        index = ForwardImageIndex(blocked)
        self.assertFalse(
            index.record(SCOPE, ["2019"], text="写不进去", images=[])
        )
        self.assertIsNone(index.lookup(["2019"], SCOPE))

    def test_quote_forward_works_without_archive_plugin(self) -> None:
        service = self.make_service()
        forward = self.build_forward(service)
        assert forward is not None
        self.assertIn("你好", forward.message_str)
        self.assert_no_foreign_plugin_dirs()

        with unittest.mock.patch(
            "plugins.wechat_golem.golem_inbound_media.lookup_message_record"
        ) as archive_lookup:
            quote = self.build_quote(service)
        archive_lookup.assert_not_called()
        assert quote is not None
        self.assertIn("- [甲 19:55] 你好", quote.quoted_text)
        self.assert_no_foreign_plugin_dirs()

    def test_quote_forward_with_corrupt_archive_keeps_placeholder(self) -> None:
        # 归档目录存在但文件损坏、自身索引又没有记录时，引用仍正常降级。
        scope_dir = (
            self.plugin_data("message_archive") / "messages" / scope_dir_name(SCOPE)
        )
        scope_dir.mkdir(parents=True)
        (scope_dir / f"{DAY}.jsonl").write_text("{broken\n", encoding="utf-8")
        service = self.make_service()
        quote = self.build_quote(service)
        assert quote is not None
        self.assertIn("聊天记录", quote.quoted_text)

    def build_forward(self, service: InboundMediaService):
        item = (
            '<dataitem datatype="1"><datadesc>你好</datadesc>'
            "<sourcename>甲</sourcename>"
            "<sourcetime>2026-11-23 19:55:31</sourcetime></dataitem>"
        )
        body = (
            "wxid_sender:\n<msg><appmsg><title>群聊的聊天记录</title>"
            "<des>预览</des><type>19</type><recorditem><recordinfo>"
            "<title>群聊的聊天记录</title>"
            f'<datalist count="1">{item}</datalist>'
            "</recordinfo></recorditem></appmsg></msg>"
        )
        raw = {
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
            "create_time": 1700000000,
            "id": 1019,
            "new_id": 2019,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {"value": body},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="test_adapter",
                self_wxid="wxid_bot",
                media=service,
            )
        )

    def build_quote(self, service: InboundMediaService):
        inner = (
            "<msg><appmsg><title>群聊的聊天记录</title><type>19</type>"
            "<recorditem></recorditem></appmsg></msg>"
        )
        escaped = (
            inner.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        refer = (
            "<refermsg><type>49</type><svrid>2019</svrid><newid>2019</newid>"
            "<displayname>甲</displayname><chatusr>wxid_sender</chatusr>"
            f"<content>{escaped}</content></refermsg>"
        )
        body = (
            "wxid_sender:\n<msg><appmsg><title>这啥</title><type>57</type>"
            f"{refer}</appmsg></msg>"
        )
        raw = {
            "sender": {"value": "wxid_sender"},
            "receiver": {"value": "wxid_bot"},
            "create_time": 1700000000,
            "id": 70,
            "new_id": 71,
            "type": 49,
            "room_id": "123@chatroom",
            "room_name": "测试群",
            "content": {"value": body},
        }
        inbound = parse_inbound(raw)
        assert inbound is not None
        return asyncio.run(
            build_rich_message(
                inbound,
                self_id="test_adapter",
                self_wxid="wxid_bot",
                media=service,
            )
        )


class StandaloneAdapterCoreTests(_IsolatedRootTestCase):
    def make_adapter(self) -> tuple[GolemPlatformAdapter, asyncio.Queue]:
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

    def test_adapter_init_and_core_text_receive_send_without_archive(self) -> None:
        adapter, queue = self.make_adapter()
        legacy_root = legacy_forward_records_root()
        assert legacy_root is not None
        self.assertEqual(
            adapter.inbound_media.forward_index.root.resolve(),
            legacy_root.resolve(),
        )
        self.assert_no_foreign_plugin_dirs()

        adapter._self_wxid = "wxid_bot"
        adapter._handle_raw(
            {
                "id": 5,
                "new_id": 6,
                "content": {"value": "你好"},
                "sender": {"value": "wxid_other"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            }
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_message_str(), "你好")
        self.assertEqual(event.get_sender_id(), "wxid_other")

        session = _FakeSession()
        adapter.client._session = session
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.FRIEND_MESSAGE,
            session_id="wxid_other",
        )
        asyncio.run(
            adapter.send_by_session(
                message_session,
                MessageChain(chain=[Plain("收到")]),
            )
        )
        self.assertEqual([call["path"] for call in session.calls], ["/api/message/text"])
        self.assertEqual(
            session.calls[0]["kwargs"]["json"],
            {"content": "收到", "receiver": "wxid_other", "remind": ""},
        )
        self.assert_no_foreign_plugin_dirs()

    def test_adapter_group_display_name_and_mention_without_archive(self) -> None:
        from plugins.wechat_golem.golem_members import GolemGroupProfile, GolemMember

        adapter, queue = self.make_adapter()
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
                    "wxid_a", nickname="原始昵称", display_name="群名片甲"
                )
            },
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_sender_name(), "群名片甲")

        class _Directory:
            def cached_profile(self, room_id):
                return GolemGroupProfile(
                    room_id=room_id,
                    members={"wxid_a": "群名片甲"},
                    member_details={
                        "wxid_a": GolemMember(
                            "wxid_a", nickname="原始昵称", display_name="群名片甲"
                        )
                    },
                )

            def stats(self) -> dict:
                return {}

        adapter.directory = _Directory()
        session = _FakeSession()
        adapter.client._session = session
        message_session = MessageSession(
            platform_name="test_adapter",
            message_type=MessageType.GROUP_MESSAGE,
            session_id="123@chatroom",
        )
        asyncio.run(
            adapter.send_by_session(
                message_session,
                MessageChain(chain=[Plain("[@群名片甲]你好")]),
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
        self.assert_no_foreign_plugin_dirs()

    def test_recall_notice_without_archive_does_not_throw_or_create_dirs(self) -> None:
        adapter, queue = self.make_adapter()
        adapter._handle_raw(GROUP_RECALL_RAW)
        event = queue.get_nowait()
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["target_message_id"], "998877")
        self.assertEqual(notice["recalled_source"], "miss")
        self.assertEqual(notice["recalled_text"], "")
        self.assertEqual(event.get_message_str(), "")
        self.assert_no_foreign_plugin_dirs()


if __name__ == "__main__":
    unittest.main()
