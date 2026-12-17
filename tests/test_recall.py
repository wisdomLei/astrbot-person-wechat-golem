"""撤回事件数据与路径工具测试（适配器不读取归档，也不向 LLM 注入提示词）。"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_recall import (  # noqa: E402
    forward_records_root,
    scope_dir_name,
)
from plugins.wechat_golem.main import WechatGolemPlugin  # noqa: E402
import plugins.wechat_golem.golem_recall as recall_module  # noqa: E402

SCOPE = "test_adapter:GroupMessage:123@chatroom"


class ModuleSurfaceTests(unittest.TestCase):
    def test_scope_dir_name(self) -> None:
        self.assertEqual(scope_dir_name(SCOPE), SCOPE.encode("utf-8").hex())
        self.assertIsNone(scope_dir_name("   "))
        self.assertIsNone(scope_dir_name(None))

    def test_forward_records_root_uses_own_plugin_data(self) -> None:
        old_root = os.environ.get("ASTRBOT_ROOT")
        try:
            with tempfile.TemporaryDirectory() as tmp:
                os.environ["ASTRBOT_ROOT"] = tmp
                root = forward_records_root()
                assert root is not None
                self.assertEqual(
                    root.resolve(),
                    (Path(tmp) / "data" / "plugin_data" / "wechat_golem" / "forward_records").resolve(),
                )
                # 只推导路径，不创建任何插件目录。
                self.assertFalse((Path(tmp) / "data").exists())
                explicit = forward_records_root(Path(tmp) / "custom")
                assert explicit is not None
                self.assertEqual(explicit, Path(tmp) / "custom" / "forward_records")
        finally:
            if old_root is None:
                os.environ.pop("ASTRBOT_ROOT", None)
            else:
                os.environ["ASTRBOT_ROOT"] = old_root

    def test_archive_lookup_and_prompt_api_removed(self) -> None:
        for name in (
            "lookup_recalled_message",
            "lookup_message_record",
            "archive_messages_root",
            "memory_messages_root",
            "message_roots",
            "archive_forward_records_root",
            "RecallContextStore",
            "default_recall_store",
            "record_recall_notice",
            "recent_recall_notices",
            "format_recent_recall_block",
            "inject_recent_recalls_into_request",
            "ARCHIVE_QUERY_TOOL",
            "RECALL_CONTEXT_BLOCK_START",
            "RECALL_CONTEXT_TTL_S",
            "RECALL_TEXT_LIMIT",
        ):
            self.assertFalse(hasattr(recall_module, name), name)
        source = Path(recall_module.__file__).read_text(encoding="utf-8")
        self.assertNotIn("message_archive", source)
        self.assertNotIn("memory_person", source)
        self.assertNotIn("archive_get_message", source)
        self.assertNotIn("recent_message_recalls", source)
        self.assertFalse(hasattr(WechatGolemPlugin, "inject_recent_recalls"))

    def test_plugin_source_has_no_ai_recall_prompt_phrases(self) -> None:
        for name in (
            "golem_recall.py",
            "golem_adapter.py",
            "golem_host.py",
            "golem_event.py",
            "main.py",
        ):
            source = (PLUGIN_ROOT / name).read_text(encoding="utf-8")
            for phrase in (
                "archive_get_message",
                "消息存档工具",
                "可用消息存档",
                "recent_message_recalls",
                "RecallContextStore",
                "inject_recent_recalls",
                "原文未找到",
            ):
                self.assertNotIn(phrase, source, f"{name}: {phrase}")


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

SELF_RECALL_RAW = {
    "content": {
        "value": '<sysmsg type="revokemsg"><revokemsg>'
        "<session>wxid_friend</session><newmsgid>998878</newmsgid>"
        "<replacemsg><![CDATA[你撤回了一条消息]]></replacemsg>"
        "</revokemsg></sysmsg>"
    },
    "create_time": 1777600802,
    "id": 3,
    "new_id": 4,
    "receiver": {"value": "wxid_friend"},
    "sender": {"value": "wxid_bot"},
    "type": 10002,
}


class RecallAdapterTests(unittest.TestCase):
    def test_recall_event_is_emitted_without_archive_and_fills_neutral_fields(self) -> None:
        old_root = os.environ.get("ASTRBOT_ROOT")
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ASTRBOT_ROOT"] = tmp
            try:
                adapter, queue = make_adapter()
                adapter._handle_raw(GROUP_RECALL_RAW)
                event = queue.get_nowait()
                notice = event.get_recall_notice()
                assert notice is not None
                self.assertEqual(notice["target_message_id"], "998877")
                self.assertEqual(notice["recalled_source"], "miss")
                self.assertEqual(notice["recalled_text"], "")
                # 空消息链，不唤醒 LLM。
                self.assertEqual(event.get_message_str(), "")
                self.assertEqual(event.message_obj.message, [])
                raw = event.message_obj.raw_message
                neutral = raw["archive_event"]
                self.assertEqual(neutral["kind"], "recall")
                self.assertEqual(neutral["target_message_id"], "998877")
                self.assertEqual(neutral["operator_id"], "wxid_zhangsan")
                self.assertEqual(neutral["author_id"], "wxid_zhangsan")
                self.assertEqual(neutral["text"], '"某甲" 撤回了一条消息')
                self.assertNotIn("recalled_text", neutral)
                self.assertEqual(raw["golem_event"]["kind"], "recall")
                # 适配器只提供数据，不附带面向 AI 的工具提示文案。
                dumped = json.dumps(raw, ensure_ascii=False)
                self.assertNotIn("archive_get_message", dumped)
                self.assertNotIn("消息存档工具", dumped)
                # 不探测、不创建其它插件目录。
                self.assertFalse((Path(tmp) / "data").exists())
            finally:
                if old_root is None:
                    os.environ.pop("ASTRBOT_ROOT", None)
                else:
                    os.environ["ASTRBOT_ROOT"] = old_root

    def test_self_recall_uses_receiver_as_scope(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_bot"
        adapter._handle_raw(SELF_RECALL_RAW)
        event = queue.get_nowait()
        self.assertEqual(event.get_session_id(), "wxid_friend")
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["target_message_id"], "998878")
        self.assertEqual(notice["kind"], "recall")
        neutral = event.message_obj.raw_message["archive_event"]
        self.assertEqual(neutral["target_message_id"], "998878")
        self.assertEqual(neutral["operator_id"], "wxid_bot")

    def test_get_recall_notice_reads_archive_event_without_golem_event(self) -> None:
        adapter, queue = make_adapter()
        adapter._handle_raw(GROUP_RECALL_RAW)
        event = queue.get_nowait()
        raw = dict(event.message_obj.raw_message)
        neutral = raw.pop("archive_event")
        raw.pop("golem_event", None)
        raw["archive_event"] = neutral
        event.message_obj.raw_message = raw
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["target_message_id"], "998877")
        self.assertEqual(notice["kind"], "recall")


if __name__ == "__main__":
    unittest.main()
