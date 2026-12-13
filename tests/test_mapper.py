"""golem_mapper 的单元测试。

测试数据取自 relaybot Go 适配器测试里的真实报文形状（core/client_test.go、
adapter_test.go），覆盖：私聊文本、群文本含 @、群文本无 @、空消息、超大消息。
"""

from __future__ import annotations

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

from astrbot.api.message_components import At, Plain  # noqa: E402
from astrbot.api.platform import MessageType  # noqa: E402

from golem_mapper import (  # noqa: E402
    build_astrbot_message,
    build_text_payload,
    parse_inbound,
    split_outbound,
    split_sender_prefix,
)

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def load_fixture(name: str) -> dict:
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class PrivateTextTests(unittest.TestCase):
    def test_private_text(self) -> None:
        inbound = parse_inbound(load_fixture("private_text.json"))
        assert inbound is not None
        self.assertFalse(inbound.is_group)
        self.assertEqual(inbound.content, "你好")
        self.assertEqual(inbound.sender_id, "wxid_a")
        self.assertEqual(inbound.receiver_id, "wxid_bot")
        self.assertEqual(inbound.message_id, "99")
        self.assertEqual(inbound.timestamp, 1_700_000_000)

        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.type, MessageType.FRIEND_MESSAGE)
        self.assertEqual(message.session_id, "wxid_a")
        self.assertIsNone(message.group)
        self.assertEqual(message.message_str, "你好")
        self.assertEqual(message.message_id, "99")
        self.assertEqual(message.sender.user_id, "wxid_a")
        self.assertEqual(len(message.message), 1)
        self.assertIsInstance(message.message[0], Plain)
        self.assertEqual(message.message[0].text, "你好")


class GroupTextTests(unittest.TestCase):
    def test_group_text_with_mention(self) -> None:
        inbound = parse_inbound(load_fixture("group_text_mention.json"))
        assert inbound is not None
        self.assertTrue(inbound.is_group)
        self.assertEqual(inbound.room_id, "123@chatroom")
        self.assertEqual(inbound.sender_id, "wxid_sender")
        # Core 放在正文前面的 "wxid_sender:" 必须剥掉，否则会挡住 @。
        self.assertEqual(inbound.content, "@机器人 echo 你好")

        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.type, MessageType.GROUP_MESSAGE)
        self.assertEqual(message.session_id, "123@chatroom")
        self.assertEqual(message.group.group_id, "123@chatroom")
        self.assertEqual(message.message_str, "@机器人 echo 你好")
        self.assertEqual(message.sender.user_id, "wxid_sender")

    def test_group_text_without_mention_uses_room_as_sender(self) -> None:
        # Core 1.0.2：sender 是群、receiver 是机器人，作者只在正文前缀里。
        inbound = parse_inbound(load_fixture("group_text_no_mention.json"))
        assert inbound is not None
        self.assertTrue(inbound.is_group)
        self.assertEqual(inbound.room_id, "123@chatroom")
        self.assertEqual(inbound.content, "你好")
        self.assertEqual(inbound.sender_id, "wxid_sender")

        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.type, MessageType.GROUP_MESSAGE)
        self.assertEqual(message.session_id, "123@chatroom")
        self.assertEqual(message.message_str, "你好")

    def test_non_wxid_prefix_without_members_is_name_only(self) -> None:
        # 现场故障：群号在 sender，正文以 "zhangsan:\n" 开头，但没有成员表。
        # 前缀只当显示名，sender_id 留空。
        inbound = parse_inbound(load_fixture("group_text_alias_prefix.json"))
        assert inbound is not None
        self.assertEqual(inbound.room_id, "123@chatroom")
        self.assertEqual(inbound.sender_id, "")
        self.assertEqual(inbound.sender_name, "zhangsan")
        self.assertEqual(inbound.content, "测试消息")

        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.session_id, "123@chatroom")
        self.assertEqual(message.sender.user_id, "")
        self.assertEqual(message.sender.nickname, "zhangsan")
        self.assertEqual(message.message_str, "测试消息")

    def test_non_wxid_prefix_matching_member_becomes_sender(self) -> None:
        inbound = parse_inbound(
            load_fixture("group_text_alias_prefix.json"),
            members={"zhangsan": "张三"},
        )
        assert inbound is not None
        self.assertEqual(inbound.sender_id, "zhangsan")
        self.assertEqual(inbound.sender_name, "张三")
        self.assertEqual(inbound.content, "测试消息")

        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.sender.user_id, "zhangsan")
        self.assertEqual(message.sender.nickname, "张三")

    def test_member_with_display_name_object(self) -> None:
        inbound = parse_inbound(
            load_fixture("group_text_alias_prefix.json"),
            members={
                "zhangsan": {
                    "nickname": "张三",
                    "display_name": "李氏尔多🐲",
                }
            },
        )
        assert inbound is not None
        self.assertEqual(inbound.sender_id, "zhangsan")
        self.assertEqual(inbound.sender_name, "李氏尔多🐲")

    def test_qq_like_member_username_is_identity_not_bridge(self) -> None:
        # qq_123214648067 形状像桥接账号，但命中成员列表时它就是成员身份。
        inbound = parse_inbound(
            {
                "id": 51,
                "new_id": 52,
                "content": {"value": "qq_123214648067:\n你好"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            },
            members={"qq_123214648067": "小号"},
        )
        assert inbound is not None
        self.assertEqual(inbound.sender_id, "qq_123214648067")
        self.assertEqual(inbound.sender_name, "小号")
        self.assertEqual(inbound.content, "你好")

    def test_wxid_prefix_uses_member_display_name(self) -> None:
        inbound = parse_inbound(
            load_fixture("group_text_mention.json"),
            members={"wxid_sender": "群名片"},
        )
        assert inbound is not None
        self.assertEqual(inbound.sender_id, "wxid_sender")
        self.assertEqual(inbound.sender_name, "群名片")
        self.assertEqual(inbound.content, "@机器人 echo 你好")

    def test_colon_text_not_in_members_is_not_eaten(self) -> None:
        inbound = parse_inbound(
            {
                "id": 53,
                "new_id": 54,
                "content": {"value": "注意: 你好"},
                "sender": {"value": "123@chatroom"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            },
            members={"zhangsan": "张三"},
        )
        assert inbound is not None
        self.assertEqual(inbound.content, "注意: 你好")
        self.assertEqual(inbound.sender_id, "")

    def test_group_name_from_receiver_name(self) -> None:
        inbound = parse_inbound(load_fixture("group_text_with_name.json"))
        assert inbound is not None
        self.assertEqual(inbound.room_name, "测试群")
        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.group.group_name, "测试群")

    def test_group_name_override_from_cache(self) -> None:
        inbound = parse_inbound(load_fixture("group_text_no_mention.json"))
        assert inbound is not None
        message = build_astrbot_message(
            inbound,
            self_id="astrbot",
            group_name="缓存群名",
        )
        assert message is not None
        self.assertEqual(message.group.group_name, "缓存群名")

    def test_ordinary_colon_text_is_kept(self) -> None:
        inbound = parse_inbound(
            {
                "id": 5,
                "new_id": 6,
                "content": {"value": "注意: 你好"},
                "receiver": {"username": "123@chatroom"},
                "type": 1,
            }
        )
        assert inbound is not None
        self.assertEqual(inbound.content, "注意: 你好")

    def test_wxid_only_prefix_becomes_sender(self) -> None:
        inbound = parse_inbound(
            {
                "id": 3,
                "new_id": 4,
                "content": {"value": "wxid_only:\n/help"},
                "receiver": {"username": "123@chatroom"},
                "type": 1,
            }
        )
        assert inbound is not None
        self.assertEqual(inbound.content, "/help")
        self.assertEqual(inbound.sender_id, "wxid_only")

    def test_bridge_prefix_is_name_only(self) -> None:
        inbound = parse_inbound(
            {
                "id": 15,
                "new_id": 16,
                "content": {"value": "qq_10580:\n好的"},
                "receiver": {"username": "123@chatroom"},
                "type": 1,
            }
        )
        assert inbound is not None
        self.assertEqual(inbound.content, "好的")
        self.assertEqual(inbound.sender_name, "qq_10580")
        self.assertEqual(inbound.sender_id, "")

    def test_split_sender_prefix(self) -> None:
        self.assertEqual(
            split_sender_prefix("zhangsan:\n@机器人 你好"),
            ("@机器人 你好", "zhangsan", True),
        )
        # 原始拆分只负责识别 "账号: 正文" 形状；是否真的剥掉由群消息的
        # 发送者/桥接账号判定决定（见 test_ordinary_colon_text_is_kept）。
        self.assertEqual(
            split_sender_prefix("注意: 你好"),
            ("你好", "注意", True),
        )
        self.assertEqual(
            split_sender_prefix("没有正文:"),
            ("没有正文:", "", False),
        )


class EdgeCaseTests(unittest.TestCase):
    def test_empty_message_is_dropped(self) -> None:
        inbound = parse_inbound(load_fixture("empty_text.json"))
        assert inbound is not None
        self.assertEqual(inbound.content, "")
        self.assertIsNone(build_astrbot_message(inbound, self_id="astrbot"))

    def test_huge_message_is_not_truncated(self) -> None:
        text = "长" * 100_000
        inbound = parse_inbound(
            {
                "id": 21,
                "new_id": 22,
                "content": {"value": text},
                "sender": {"value": "wxid_a"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
                "create_time": 1700000000,
            }
        )
        assert inbound is not None
        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(len(message.message_str), 100_000)
        self.assertEqual(message.message_str, text)
        payload = build_text_payload("wxid_a", message.message_str, [])
        self.assertEqual(payload["content"], text)
        self.assertEqual(len(payload["content"]), 100_000)

    def test_non_text_message_is_dropped(self) -> None:
        inbound = parse_inbound(
            {
                "id": 7,
                "new_id": 8,
                "type": 3,
                "content": {"value": "<msg><img /></msg>"},
                "sender": {"value": "wxid_a"},
                "receiver": {"value": "wxid_bot"},
            }
        )
        assert inbound is not None
        self.assertEqual(inbound.message_type, 3)
        self.assertIsNone(build_astrbot_message(inbound, self_id="astrbot"))

    def test_string_content_and_missing_type(self) -> None:
        inbound = parse_inbound(
            {
                "id": 1,
                "content": "hi",
                "sender": "wxid_a",
                "receiver": "wxid_bot",
            }
        )
        assert inbound is not None
        self.assertIsNone(inbound.message_type)
        message = build_astrbot_message(inbound, self_id="astrbot")
        assert message is not None
        self.assertEqual(message.message_str, "hi")

    def test_message_id_falls_back_to_hash(self) -> None:
        inbound = parse_inbound({"content": "hi", "sender": "wxid_a", "type": 1})
        assert inbound is not None
        self.assertTrue(inbound.message_id.startswith("raw:"))

    def test_private_ordinary_colon_text_keeps_prefix(self) -> None:
        inbound = parse_inbound(
            {
                "id": 43,
                "new_id": 44,
                "content": {"value": "注意: 你好"},
                "sender": {"value": "wxid_a"},
                "receiver": {"value": "wxid_bot"},
                "type": 1,
            }
        )
        assert inbound is not None
        self.assertEqual(inbound.content, "注意: 你好")


class OutboundTests(unittest.TestCase):
    def test_group_at_with_name(self) -> None:
        outbound = split_outbound([At(qq="wxid_a", name="张三"), Plain("你好")])
        self.assertEqual(outbound.text, "@张三 你好")
        self.assertEqual(outbound.mentions, ["wxid_a"])
        self.assertEqual(outbound.unsupported, [])

    def test_group_at_without_name_keeps_remind_only(self) -> None:
        outbound = split_outbound([At(qq="wxid_a"), Plain("你好")])
        self.assertEqual(outbound.text, "你好")
        self.assertEqual(outbound.mentions, ["wxid_a"])

    def test_plain_only(self) -> None:
        outbound = split_outbound([Plain("你好")])
        self.assertEqual(outbound.text, "你好")
        self.assertEqual(outbound.mentions, [])

    def test_unsupported_component_is_reported(self) -> None:
        outbound = split_outbound([Plain("看这个"), object()])
        self.assertEqual(outbound.text, "看这个")
        self.assertEqual(outbound.unsupported, ["object"])

    def test_empty_chain(self) -> None:
        outbound = split_outbound([])
        self.assertEqual(outbound.text, "")
        self.assertEqual(outbound.mentions, [])

    def test_build_text_payload(self) -> None:
        payload = build_text_payload("room@chatroom", "hello", ["wxid_a", "wxid_b"])
        self.assertEqual(payload["receiver"], "room@chatroom")
        self.assertEqual(payload["content"], "hello")
        self.assertEqual(payload["remind"], "wxid_a,wxid_b")


if __name__ == "__main__":
    unittest.main()
