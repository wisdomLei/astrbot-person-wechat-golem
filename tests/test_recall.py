"""撤回原文反查测试：命中、未命中、目录缺失、坏行、跨 scope、截断。"""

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

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_recall import (  # noqa: E402
    RECALL_TEXT_LIMIT,
    archive_messages_root,
    lookup_message_record,
    lookup_recalled_message,
    memory_messages_root,
    message_roots,
    scope_dir_name,
)

NOW = datetime(2026, 5, 1, 12, 0, 0)
DAY = "2026-05-01"
SCOPE = "test_adapter:GroupMessage:123@chatroom"
OTHER_SCOPE = "test_adapter:FriendMessage:wxid_other"
TARGET_ID = "9001"


def make_record(**overrides):
    record = {
        "at": "2026-05-01T10:00:00+08:00",
        "ts": 1777600800,
        "scope": SCOPE,
        "sender_id": "wxid_zhangsan",
        "sender_name": "合成昵称",
        "message_id": TARGET_ID,
        "text": "原始消息内容",
        "direction": "in",
        "at_bot": False,
        "types": ["text"],
    }
    record.update(overrides)
    return record


def write_day(root: Path, scope: str, day: str, lines: list[str]) -> Path:
    directory = root / scope_dir_name(scope)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"{day}.jsonl"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def json_line(record: dict) -> str:
    return json.dumps(record, ensure_ascii=False)


class RecallLookupTests(unittest.TestCase):
    def test_hit_in_current_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(root, SCOPE, DAY, [json_line(make_record())])
            origin = lookup_recalled_message(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert origin is not None
        self.assertEqual(origin["recalled_text"], "原始消息内容")
        self.assertEqual(origin["recalled_sender_id"], "wxid_zhangsan")
        self.assertEqual(origin["recalled_sender_name"], "合成昵称")
        self.assertEqual(origin["recalled_message_type"], "text")
        self.assertEqual(origin["recalled_at"], "2026-05-01T10:00:00+08:00")
        self.assertEqual(origin["recalled_source"], "memory_person")

    def test_miss_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [json_line(make_record(message_id="other-id"))],
            )
            self.assertIsNone(
                lookup_recalled_message(TARGET_ID, SCOPE, root=root, now=NOW)
            )

    def test_missing_directory_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "not-there"
            self.assertIsNone(
                lookup_recalled_message(TARGET_ID, SCOPE, root=root, now=NOW)
            )

    def test_corrupt_lines_are_skipped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [
                    "{not valid json",
                    "[]",
                    json_line({"message_id": TARGET_ID, "text": ""}),
                    json_line(make_record(text="坏行之后仍能命中")),
                ],
            )
            origin = lookup_recalled_message(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert origin is not None
        self.assertEqual(origin["recalled_text"], "坏行之后仍能命中")

    def test_cross_scope_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                OTHER_SCOPE,
                DAY,
                [json_line(make_record(scope=OTHER_SCOPE, text="换了个会话"))],
            )
            origin = lookup_recalled_message(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert origin is not None
        self.assertEqual(origin["recalled_text"], "换了个会话")
        self.assertEqual(origin["recalled_source"], "memory_person")

    def test_long_text_is_truncated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [json_line(make_record(text="长" * 800))],
            )
            origin = lookup_recalled_message(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert origin is not None
        self.assertEqual(len(origin["recalled_text"]), RECALL_TEXT_LIMIT)
        self.assertEqual(origin["recalled_text"], "长" * RECALL_TEXT_LIMIT)

    def test_recalled_message_type_uses_first_kind(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [json_line(make_record(types=["at", "text"]))],
            )
            origin = lookup_recalled_message(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert origin is not None
        self.assertEqual(origin["recalled_message_type"], "at")


class MessageRecordLookupTests(unittest.TestCase):
    def test_candidate_ids_match_any_order(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [json_line(make_record(message_id="2002", text="转发聊天记录正文"))],
            )
            record = lookup_message_record(
                ("1001", "2002"),
                SCOPE,
                root=root,
                now=NOW,
            )
        assert record is not None
        self.assertEqual(record["message_id"], "2002")
        self.assertEqual(record["text"], "转发聊天记录正文")

    def test_candidate_ids_miss_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(root, SCOPE, DAY, [json_line(make_record(message_id="2002"))])
            self.assertIsNone(
                lookup_message_record(
                    ("1001", "1003"),
                    SCOPE,
                    root=root,
                    now=NOW,
                )
            )

    def test_returns_full_record_text_without_recall_truncation(self) -> None:
        long_text = "转" * 800
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(
                root,
                SCOPE,
                DAY,
                [json_line(make_record(text=long_text))],
            )
            record = lookup_message_record(
                TARGET_ID,
                SCOPE,
                root=root,
                now=NOW,
            )
        assert record is not None
        self.assertEqual(len(record["text"]), 800)

    def test_empty_target_ids_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_day(root, SCOPE, DAY, [json_line(make_record())])
            self.assertIsNone(
                lookup_message_record(("", "  "), SCOPE, root=root, now=NOW)
            )


class MemoryRootTests(unittest.TestCase):
    def setUp(self) -> None:
        self.old_root = os.environ.get("ASTRBOT_ROOT")

    def tearDown(self) -> None:
        if self.old_root is None:
            os.environ.pop("ASTRBOT_ROOT", None)
        else:
            os.environ["ASTRBOT_ROOT"] = self.old_root

    def test_configured_messages_dir_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            config_dir = data / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "memory_person_config.json").write_text(
                json.dumps({"messages_dir": "chat"}, ensure_ascii=False),
                encoding="utf-8",
            )
            expected = data / "plugin_data" / "memory_person" / "chat"
            expected.mkdir(parents=True)
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertEqual(memory_messages_root().resolve(), expected.resolve())

    def test_default_messages_dir_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            expected = (
                data / "plugin_data" / "memory_person" / "memory" / "messages"
            )
            expected.mkdir(parents=True)
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertEqual(memory_messages_root().resolve(), expected.resolve())

    def test_missing_memory_person_degrades_to_none(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertIsNone(memory_messages_root())

    def test_archive_messages_dir_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            expected = data / "plugin_data" / "message_archive" / "messages"
            expected.mkdir(parents=True)
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertEqual(archive_messages_root().resolve(), expected.resolve())
            roots = message_roots()
            self.assertEqual(
                [(source, path.resolve()) for source, path in roots],
                [("message_archive", expected.resolve())],
            )

    def test_archive_data_dir_override_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            config_dir = data / "config"
            config_dir.mkdir(parents=True)
            (config_dir / "message_archive_config.json").write_text(
                json.dumps({"data_dir": "store"}, ensure_ascii=False),
                encoding="utf-8",
            )
            expected = (
                data / "plugin_data" / "message_archive" / "store" / "messages"
            )
            expected.mkdir(parents=True)
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertEqual(archive_messages_root().resolve(), expected.resolve())

    def test_archive_preferred_over_legacy_and_legacy_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            archive_root = data / "plugin_data" / "message_archive" / "messages"
            legacy_root = (
                data / "plugin_data" / "memory_person" / "memory" / "messages"
            )
            write_day(
                archive_root,
                SCOPE,
                DAY,
                [json_line(make_record(text="归档命中"))],
            )
            write_day(
                legacy_root,
                SCOPE,
                DAY,
                [json_line(make_record(text="旧副本命中"))],
            )
            os.environ["ASTRBOT_ROOT"] = tmp
            origin = lookup_recalled_message(TARGET_ID, SCOPE, now=NOW)
            self.assertIsNotNone(origin)
            assert origin is not None
            self.assertEqual(origin["recalled_text"], "归档命中")
            self.assertEqual(origin["recalled_source"], "message_archive")
            self.assertEqual(
                [source for source, _ in message_roots()],
                ["message_archive", "memory_person"],
            )

            # 删掉归档文件后回退到旧 memory_person 副本。
            (archive_root / scope_dir_name(SCOPE) / f"{DAY}.jsonl").unlink()
            origin = lookup_recalled_message(TARGET_ID, SCOPE, now=NOW)
            self.assertIsNotNone(origin)
            assert origin is not None
            self.assertEqual(origin["recalled_text"], "旧副本命中")
            self.assertEqual(origin["recalled_source"], "memory_person")

    def test_archive_missing_falls_back_to_legacy_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            data = Path(tmp) / "data"
            legacy_root = data / "plugin_data" / "memory_person" / "messages"
            write_day(
                legacy_root,
                SCOPE,
                DAY,
                [json_line(make_record(text="简写旧目录"))],
            )
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertIsNone(archive_messages_root())
            origin = lookup_recalled_message(TARGET_ID, SCOPE, now=NOW)
            self.assertIsNotNone(origin)
            assert origin is not None
            self.assertEqual(origin["recalled_text"], "简写旧目录")
            self.assertEqual(origin["recalled_source"], "memory_person")

    def test_no_archive_and_no_legacy_degrades_to_miss(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.environ["ASTRBOT_ROOT"] = tmp
            self.assertEqual(message_roots(), [])
            self.assertIsNone(lookup_recalled_message(TARGET_ID, SCOPE, now=NOW))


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
    def test_recall_hit_enriches_golem_event(self) -> None:
        adapter, queue = make_adapter()
        origin = {
            "recalled_text": "被撤回的内容",
            "recalled_sender_id": "wxid_zhangsan",
            "recalled_sender_name": "合成昵称",
            "recalled_message_type": "text",
            "recalled_at": "2026-05-01T10:00:00+08:00",
            "recalled_source": "memory_person",
        }
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_adapter.lookup_recalled_message",
            return_value=origin,
        ) as lookup:
            adapter._handle_raw(GROUP_RECALL_RAW)

        lookup.assert_called_once_with(
            "998877",
            "test_adapter:GroupMessage:123@chatroom",
        )
        event = queue.get_nowait()
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["target_message_id"], "998877")
        self.assertEqual(notice["recalled_text"], "被撤回的内容")
        self.assertEqual(notice["recalled_sender_id"], "wxid_zhangsan")
        self.assertEqual(notice["recalled_sender_name"], "合成昵称")
        self.assertEqual(notice["recalled_message_type"], "text")
        self.assertEqual(notice["recalled_at"], "2026-05-01T10:00:00+08:00")
        self.assertEqual(notice["recalled_source"], "memory_person")
        # 仍然保持空消息链，不唤醒 LLM。
        self.assertEqual(event.get_message_str(), "")
        self.assertEqual(event.message_obj.message, [])

    def test_self_recall_uses_receiver_as_scope(self) -> None:
        adapter, queue = make_adapter()
        adapter._self_wxid = "wxid_bot"
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_adapter.lookup_recalled_message",
            return_value=None,
        ) as lookup:
            adapter._handle_raw(SELF_RECALL_RAW)

        lookup.assert_called_once_with(
            "998878",
            "test_adapter:FriendMessage:wxid_friend",
        )
        event = queue.get_nowait()
        self.assertEqual(event.get_session_id(), "wxid_friend")

    def test_recall_miss_keeps_event_with_miss_source(self) -> None:
        adapter, queue = make_adapter()
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_adapter.lookup_recalled_message",
            return_value=None,
        ):
            adapter._handle_raw(GROUP_RECALL_RAW)

        event = queue.get_nowait()
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["recalled_source"], "miss")
        self.assertEqual(notice["recalled_text"], "")
        self.assertEqual(event.get_message_str(), "")

    def test_recall_lookup_failure_does_not_drop_event(self) -> None:
        adapter, queue = make_adapter()
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_adapter.lookup_recalled_message",
            side_effect=OSError("disk gone"),
        ):
            adapter._handle_raw(GROUP_RECALL_RAW)

        event = queue.get_nowait()
        notice = event.get_recall_notice()
        assert notice is not None
        self.assertEqual(notice["recalled_source"], "miss")


if __name__ == "__main__":
    unittest.main()
