"""golem_host 单测：入站撤回、出站撤回/拍一拍、配置读取。"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from astrbot.api.message_components import Plain, Poke  # noqa: E402
from astrbot.api.platform import MessageType  # noqa: E402

from plugins.wechat_golem.golem_host import (  # noqa: E402
    GolemHostActions,
    GolemRevokeUnsupportedError,
    build_recall_message,
    parse_revoke_notice,
    resolve_host_config,
    resolve_poke_targets,
    split_pokes,
)

SELF_REVOKE = {
    "content": {
        "value": '<sysmsg type="revokemsg"><revokemsg><session>wxid_friend</session>'
        "<msgid>1234567890</msgid><newmsgid>1111111111111111111</newmsgid>"
        "<replacemsg><![CDATA[你撤回了一条消息]]></replacemsg></revokemsg></sysmsg>"
    },
    "create_time": 1700000000,
    "id": 892135519,
    "new_id": 3263121299,
    "receiver": {"value": "wxid_friend"},
    "sender": {"value": "wxid_bot"},
    "type": 10002,
}

GROUP_REVOKE = {
    "content": {
        "value": '<sysmsg type="revokemsg"><revokemsg><session>123@chatroom</session>'
        "<newmsgid>998877</newmsgid>"
        '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg></revokemsg></sysmsg>'
    },
    "create_time": 1700000001,
    "id": 1,
    "new_id": 2,
    "room_id": "123@chatroom",
    "receiver": {"value": "wxid_bot"},
    "sender": {"value": "wxid_zhangsan"},
    "type": 10002,
}

# 合成形状：群消息的 sender 是房间号，撤回人只在正文前缀里。
GROUP_REVOKE_WITH_OPERATOR = {
    "content": {
        "value": "wxid_sender:\n"
        '<sysmsg type="revokemsg"><revokemsg>'
        "<session>123456789@chatroom</session>"
        "<msgid>397134030</msgid><newmsgid>787860526736000041</newmsgid>"
        '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg>'
        "</revokemsg></sysmsg>"
    },
    "create_time": 1700000002,
    "id": 3,
    "new_id": 5166280283473572752,
    "sender": {"value": "123456789@chatroom"},
    "receiver": {"value": "wxid_friend"},
    "type": 10002,
}


class RevokeNoticeTests(unittest.TestCase):
    def test_parse_self_revoke(self) -> None:
        notice = parse_revoke_notice(SELF_REVOKE)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertEqual(notice.target_message_id, "1111111111111111111")
        self.assertEqual(notice.text, "你撤回了一条消息")
        self.assertFalse(notice.is_group)
        self.assertEqual(notice.sender_id, "wxid_bot")
        self.assertEqual(notice.receiver_id, "wxid_friend")
        self.assertEqual(notice.timestamp, 1700000000)
        self.assertFalse(notice.member_revoke)

    def test_parse_group_revoke(self) -> None:
        notice = parse_revoke_notice(GROUP_REVOKE)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertTrue(notice.is_group)
        self.assertEqual(notice.room_id, "123@chatroom")
        self.assertEqual(notice.target_message_id, "998877")
        self.assertIn("撤回了一条消息", notice.text)

    def test_group_revoke_operator_from_content_prefix(self) -> None:
        # sender 是房间号时，操作人必须从正文前缀取。
        notice = parse_revoke_notice(GROUP_REVOKE_WITH_OPERATOR)
        assert notice is not None
        self.assertEqual(notice.sender_id, "wxid_sender")
        self.assertEqual(notice.room_id, "123456789@chatroom")
        self.assertEqual(notice.target_message_id, "787860526736000041")

        message = build_recall_message(notice, self_id="wxid_bot")
        assert message is not None
        self.assertEqual(message.session_id, "123456789@chatroom")
        self.assertEqual(message.sender.user_id, "wxid_sender")
        self.assertEqual(message.message, [])
        marker = message.raw_message["golem_event"]
        self.assertEqual(marker["operator_id"], "wxid_sender")
        self.assertEqual(marker["author_id"], "wxid_sender")
        self.assertEqual(marker["target_message_id"], "787860526736000041")

    def test_group_revoke_alias_prefix_resolves_via_members(self) -> None:
        # 前缀是群昵称时按成员表反查出 wxid。
        raw = dict(GROUP_REVOKE_WITH_OPERATOR)
        raw["content"] = {
            "value": "张三:\n" + GROUP_REVOKE_WITH_OPERATOR["content"]["value"].split("\n", 1)[1]
        }
        notice = parse_revoke_notice(
            raw,
            members={"wxid_sender": "张三"},
        )
        assert notice is not None
        self.assertEqual(notice.sender_id, "wxid_sender")
        self.assertEqual(notice.sender_name, "张三")

    def test_group_revoke_alias_username_resolves_via_members(self) -> None:
        # 与 golem_mapper 一致：前缀命中成员 username 时它就是身份。
        raw = dict(GROUP_REVOKE_WITH_OPERATOR)
        raw["content"] = {
            "value": "alias_user:\n" + GROUP_REVOKE_WITH_OPERATOR["content"]["value"].split("\n", 1)[1]
        }
        notice = parse_revoke_notice(raw, members={"alias_user": "别名成员"})
        assert notice is not None
        self.assertEqual(notice.sender_id, "alias_user")
        self.assertEqual(notice.sender_name, "别名成员")

    def test_group_revoke_unresolved_alias_does_not_raise(self) -> None:
        raw = dict(GROUP_REVOKE_WITH_OPERATOR)
        raw["content"] = {
            "value": "无名昵称:\n" + GROUP_REVOKE_WITH_OPERATOR["content"]["value"].split("\n", 1)[1]
        }
        notice = parse_revoke_notice(raw, members={})
        assert notice is not None
        self.assertEqual(notice.sender_id, "无名昵称")
        self.assertEqual(notice.sender_name, "无名昵称")
        message = build_recall_message(notice, self_id="wxid_bot")
        assert message is not None
        self.assertEqual(message.session_id, "123456789@chatroom")

    def test_parse_escaped_and_json_content(self) -> None:
        raw = {
            "content": {
                "value": "&lt;sysmsg type=&quot;revokemsg&quot;&gt;&lt;revokemsg&gt;"
                "&lt;newmsgid&gt;5566&lt;/newmsgid&gt;&lt;/revokemsg&gt;&lt;/sysmsg&gt;"
            },
            "sender": "wxid_a",
            "receiver": "wxid_b",
            "type": "10002",
        }
        notice = parse_revoke_notice(raw)
        self.assertIsNotNone(notice)
        assert notice is not None
        self.assertEqual(notice.target_message_id, "5566")

    def test_non_revoke_is_none(self) -> None:
        self.assertIsNone(parse_revoke_notice({"type": 1, "content": {"value": "你好"}}))
        self.assertIsNone(
            parse_revoke_notice(
                {"type": 10002, "content": {"value": "<sysmsg type=\"other\"></sysmsg>"}}
            )
        )
        self.assertIsNone(
            parse_revoke_notice(
                {
                    "type": 10002,
                    "content": {"value": '<sysmsg type="revokemsg"></sysmsg>'},
                }
            )
        )
        self.assertIsNone(parse_revoke_notice({}))

    def test_member_revoke_clears_author(self) -> None:
        raw = dict(GROUP_REVOKE)
        raw["content"] = {
            "value": '<sysmsg type="revokemsg"><revokemsg><newmsgid>1</newmsgid>'
            "<replacemsg><![CDATA[\"管理员\" 撤回了成员消息]]></replacemsg>"
            "</revokemsg></sysmsg>"
        }
        notice = parse_revoke_notice(raw)
        assert notice is not None
        self.assertTrue(notice.member_revoke)
        message = build_recall_message(notice, self_id="wxid_bot")
        assert message is not None
        marker = message.raw_message["golem_event"]
        self.assertEqual(marker["author_id"], "")
        self.assertEqual(marker["operator_id"], "wxid_zhangsan")


class RecallMessageTests(unittest.TestCase):
    def test_group_recall_message_shape(self) -> None:
        notice = parse_revoke_notice(GROUP_REVOKE)
        assert notice is not None
        message = build_recall_message(
            notice,
            self_id="wxid_bot",
            group_name="备用群名",
        )
        assert message is not None
        self.assertEqual(message.type, MessageType.GROUP_MESSAGE)
        self.assertEqual(message.session_id, "123@chatroom")
        self.assertEqual(message.group.group_id, "123@chatroom")
        self.assertEqual(message.message, [])
        self.assertEqual(message.message_str, "")
        self.assertEqual(message.sender.user_id, "wxid_zhangsan")
        marker = message.raw_message["golem_event"]
        self.assertEqual(marker["kind"], "recall")
        self.assertEqual(marker["target_message_id"], "998877")
        self.assertTrue(message.message_id.startswith("recall:123@chatroom:998877"))

    def test_group_recall_falls_back_to_cached_name(self) -> None:
        raw = dict(GROUP_REVOKE)
        raw.pop("room_id")
        raw["receiver"] = {"value": "123@chatroom"}
        notice = parse_revoke_notice(raw)
        assert notice is not None
        message = build_recall_message(notice, self_id="wxid_bot", group_name="入站群名")
        assert message is not None
        self.assertEqual(message.group.group_name, "入站群名")

    def test_private_recall_uses_sender_as_session(self) -> None:
        raw = dict(GROUP_REVOKE)
        raw.pop("room_id")
        raw["sender"] = {"value": "wxid_friend"}
        raw["receiver"] = {"value": "wxid_bot"}
        notice = parse_revoke_notice(raw)
        assert notice is not None
        message = build_recall_message(notice, self_id="wxid_bot")
        assert message is not None
        self.assertEqual(message.type, MessageType.FRIEND_MESSAGE)
        self.assertEqual(message.session_id, "wxid_friend")
        self.assertEqual(notice.sender_id, "wxid_friend")
        self.assertEqual(message.sender.user_id, "wxid_friend")

    def test_self_recall_uses_receiver_as_session(self) -> None:
        notice = parse_revoke_notice(SELF_REVOKE)
        assert notice is not None
        message = build_recall_message(notice, self_id="wxid_bot")
        assert message is not None
        self.assertEqual(message.type, MessageType.FRIEND_MESSAGE)
        self.assertEqual(message.session_id, "wxid_friend")

    def test_missing_session_returns_none(self) -> None:
        raw = {
            "type": 10002,
            "content": {"value": '<sysmsg type="revokemsg"><newmsgid>9</newmsgid></sysmsg>'},
        }
        notice = parse_revoke_notice(raw)
        assert notice is not None
        self.assertIsNone(build_recall_message(notice, self_id="wxid_bot"))


class PokeTests(unittest.TestCase):
    def test_split_pokes_extracts_target_and_keeps_rest(self) -> None:
        chain = [Poke(id="wxid_a"), Plain("你好")]
        targets, rest = split_pokes(chain)
        self.assertEqual(targets, ["wxid_a"])
        self.assertEqual(len(rest), 1)
        self.assertIsInstance(rest[0], Plain)

    def test_split_pokes_without_poke_returns_none(self) -> None:
        chain = [Plain("你好")]
        targets, rest = split_pokes(chain)
        self.assertIsNone(targets)
        self.assertEqual(rest, chain)

    def test_split_pokes_accepts_legacy_qq_field(self) -> None:
        targets, _ = split_pokes([Poke(qq="wxid_legacy")])
        self.assertEqual(targets, ["wxid_legacy"])

    def test_resolve_poke_targets_private_defaults_to_receiver(self) -> None:
        self.assertEqual(resolve_poke_targets([""], "wxid_friend"), ["wxid_friend"])

    def test_resolve_poke_targets_group_drops_empty(self) -> None:
        self.assertEqual(resolve_poke_targets(["", "wxid_member"], "123@chatroom"), ["wxid_member"])
        self.assertEqual(resolve_poke_targets([""], "123@chatroom"), [])


class FakeRecorder:
    def __init__(self, result=None, error=None) -> None:
        self.calls: list[dict] = []
        self.result = result if result is not None else {"code": 0}
        self.error = error

    async def _request_json(self, method, path, *, params=None, payload=None, timeout=None, send=False):
        self.calls.append(
            {
                "method": method,
                "path": path,
                "payload": payload,
                "send": send,
            }
        )
        if self.error is not None:
            raise self.error
        return self.result


class HostActionTests(unittest.TestCase):
    def test_pat_posts_expected_payload(self) -> None:
        recorder = FakeRecorder()
        actions = GolemHostActions(recorder)
        asyncio.run(actions.pat("123@chatroom", "wxid_member"))
        self.assertEqual(len(recorder.calls), 1)
        call = recorder.calls[0]
        self.assertEqual(call["method"], "POST")
        self.assertEqual(call["path"], "/api/message/pat")
        self.assertEqual(
            call["payload"],
            {"receiver": "123@chatroom", "patted_username": "wxid_member"},
        )
        self.assertTrue(call["send"])

    def test_pat_rejects_empty_target(self) -> None:
        actions = GolemHostActions(FakeRecorder())
        with self.assertRaises(ValueError):
            asyncio.run(actions.pat("wxid_a", ""))

    def test_revoke_with_receipt_posts_all_fields(self) -> None:
        recorder = FakeRecorder()
        actions = GolemHostActions(recorder)
        asyncio.run(
            actions.revoke(
                "wxid_friend",
                "3263121299",
                client_id="87654321",
                create_time=1700000000,
            )
        )
        self.assertEqual(len(recorder.calls), 1)
        call = recorder.calls[0]
        self.assertEqual(call["path"], "/api/message/revoke")
        self.assertEqual(
            call["payload"],
            {
                "receiver": "wxid_friend",
                "new_id": 3263121299,
                "client_id": 87654321,
                "create_time": 1700000000,
            },
        )
        self.assertTrue(call["send"])

    def test_revoke_without_receipt_does_not_call_core(self) -> None:
        recorder = FakeRecorder()
        actions = GolemHostActions(recorder)
        with self.assertRaises(GolemRevokeUnsupportedError):
            asyncio.run(actions.revoke("wxid_friend", "3263121299"))
        self.assertEqual(recorder.calls, [])

    def test_revoke_with_bad_new_id_does_not_call_core(self) -> None:
        recorder = FakeRecorder()
        actions = GolemHostActions(recorder)
        with self.assertRaises(GolemRevokeUnsupportedError):
            asyncio.run(
                actions.revoke(
                    "wxid_friend",
                    "abc",
                    client_id="1",
                    create_time=1,
                )
            )
        self.assertEqual(recorder.calls, [])


class HostConfigTests(unittest.TestCase):
    def test_defaults(self) -> None:
        config = resolve_host_config({})
        self.assertEqual(config.base_url, "http://127.0.0.1:18080")
        self.assertEqual(config.group_info_cache_ttl_s, 300)
        self.assertEqual(config.group_profile_cache_ttl_s, 600)
        self.assertTrue(config.download_images)
        self.assertTrue(config.download_voice)
        self.assertTrue(config.download_video)
        self.assertTrue(config.download_files)
        self.assertTrue(config.forward_record_render)
        self.assertEqual(config.forward_record_max_items, 50)

    def test_coerces_strings_and_clamps_values(self) -> None:
        config = resolve_host_config(
            {
                "base_url": " http://core:18080/ ",
                "group_info_cache_ttl_s": "0",
                "group_profile_cache_ttl_s": "-5",
                "download_images": "false",
                "download_voice": 0,
                "download_video": "no",
                "download_files": "off",
                "forward_record_render": "false",
                "forward_record_max_items": "20",
            }
        )
        self.assertEqual(config.base_url, "http://core:18080")
        self.assertEqual(config.group_info_cache_ttl_s, 0)
        self.assertEqual(config.group_profile_cache_ttl_s, 0)
        self.assertFalse(config.download_images)
        self.assertFalse(config.download_voice)
        self.assertFalse(config.download_video)
        self.assertFalse(config.download_files)
        self.assertFalse(config.forward_record_render)
        self.assertEqual(config.forward_record_max_items, 20)

    def test_invalid_numbers_fall_back_to_defaults(self) -> None:
        config = resolve_host_config(
            {
                "group_info_cache_ttl_s": "abc",
                "group_profile_cache_ttl_s": None,
            }
        )
        self.assertEqual(config.group_info_cache_ttl_s, 300)
        self.assertEqual(config.group_profile_cache_ttl_s, 600)


if __name__ == "__main__":
    unittest.main()
