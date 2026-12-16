"""撤回上下文注入测试：内存存储、TTL、会话隔离、插件经 system_prompt 注入。"""

from __future__ import annotations

import asyncio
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

from astrbot.api.provider import ProviderRequest  # noqa: E402

from plugins.wechat_golem.golem_adapter import GolemPlatformAdapter  # noqa: E402
from plugins.wechat_golem.golem_recall import (  # noqa: E402
    RECALL_CONTEXT_BLOCK_END,
    RECALL_CONTEXT_BLOCK_START,
    RECALL_CONTEXT_TTL_S,
    RecallContextStore,
    default_recall_store,
    inject_recent_recalls_into_request,
    recent_recall_notices,
)
from plugins.wechat_golem.main import WechatGolemPlugin  # noqa: E402

GROUP_SCOPE = "test_adapter:GroupMessage:123@chatroom"
OTHER_SCOPE = "test_adapter:GroupMessage:456@chatroom"
NOW = 1_800_000_000.0


def make_marker(**overrides):
    marker = {
        "kind": "recall",
        "target_message_id": "998877",
        "text": '"张三" 撤回了一条消息',
        "operator_id": "wxid_zhangsan",
        "operator_name": "张三",
        "author_id": "wxid_zhangsan",
        "author_name": "张三",
        "room_id": "123@chatroom",
        "member_revoke": False,
        "recalled_text": "被撤回的原文内容",
        "recalled_sender_id": "wxid_zhangsan",
        "recalled_sender_name": "张三",
        "recalled_message_type": "text",
        "recalled_at": "2026-05-01T10:00:00+08:00",
        "recalled_source": "memory_person",
    }
    marker.update(overrides)
    return marker


class FakeEvent:
    def __init__(self, umo: str, platform_name: str = "wechat_golem") -> None:
        self.unified_msg_origin = umo
        self._platform_name = platform_name

    def get_platform_name(self) -> str:
        return self._platform_name


class RecallContextStoreTests(unittest.TestCase):
    def test_block_contains_operator_author_text_and_time(self) -> None:
        store = RecallContextStore()
        stamp = int(NOW) - 30
        store.record(
            GROUP_SCOPE,
            make_marker(
                operator_name="张三",
                author_name="李四",
                recalled_text="撤回了这句话",
            ),
            timestamp=stamp,
            now=NOW,
        )
        block = store.format_block(GROUP_SCOPE, now=NOW + 10)
        self.assertTrue(block.startswith(RECALL_CONTEXT_BLOCK_START))
        self.assertTrue(block.endswith(RECALL_CONTEXT_BLOCK_END))
        self.assertIn("操作者：张三", block)
        self.assertIn("原作者：李四", block)
        self.assertIn("撤回了这句话", block)
        expected_time = datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
        self.assertIn(expected_time, block)

    def test_miss_entry_says_original_not_found(self) -> None:
        store = RecallContextStore()
        store.record(
            GROUP_SCOPE,
            make_marker(
                recalled_text="",
                recalled_source="miss",
                recalled_sender_name="",
                author_name="",
            ),
            timestamp=int(NOW),
            now=NOW,
        )
        block = store.format_block(GROUP_SCOPE, now=NOW)
        self.assertIn("原文未找到", block)
        self.assertIn("撤回提示", block)

    def test_ttl_expires_entries(self) -> None:
        store = RecallContextStore(ttl_s=RECALL_CONTEXT_TTL_S)
        store.record(GROUP_SCOPE, make_marker(), timestamp=int(NOW), now=NOW)
        self.assertEqual(len(store.recent(GROUP_SCOPE, now=NOW + 60)), 1)
        self.assertEqual(
            len(store.recent(GROUP_SCOPE, now=NOW + RECALL_CONTEXT_TTL_S - 1)),
            1,
        )
        self.assertEqual(
            store.recent(GROUP_SCOPE, now=NOW + RECALL_CONTEXT_TTL_S + 1),
            [],
        )
        self.assertEqual(
            store.format_block(GROUP_SCOPE, now=NOW + RECALL_CONTEXT_TTL_S + 1),
            "",
        )

    def test_items_are_bounded_and_same_target_deduplicated(self) -> None:
        store = RecallContextStore(max_items=3)
        for index in range(1, 6):
            store.record(
                GROUP_SCOPE,
                make_marker(
                    target_message_id=str(index),
                    recalled_text=f"原文{index}",
                ),
                timestamp=int(NOW) + index,
                now=NOW + index,
            )
        recent = store.recent(GROUP_SCOPE, now=NOW + 10)
        self.assertEqual(
            [item["target_message_id"] for item in recent],
            ["3", "4", "5"],
        )
        store.record(
            GROUP_SCOPE,
            make_marker(target_message_id="4", recalled_text="更新后的原文4"),
            timestamp=int(NOW) + 11,
            now=NOW + 11,
        )
        recent = store.recent(GROUP_SCOPE, now=NOW + 12)
        self.assertEqual(
            [item["target_message_id"] for item in recent],
            ["3", "5", "4"],
        )
        self.assertEqual(recent[-1]["recalled_text"], "更新后的原文4")

    def test_sessions_are_isolated(self) -> None:
        store = RecallContextStore()
        store.record(
            GROUP_SCOPE,
            make_marker(recalled_text="群A的撤回"),
            timestamp=int(NOW),
            now=NOW,
        )
        self.assertEqual(len(store.recent(GROUP_SCOPE, now=NOW)), 1)
        self.assertEqual(store.recent(OTHER_SCOPE, now=NOW), [])
        self.assertEqual(store.format_block(OTHER_SCOPE, now=NOW), "")

    def test_max_sessions_evicts_oldest(self) -> None:
        store = RecallContextStore(max_sessions=2)
        for index, scope in enumerate(
            ("scope:1", "scope:2", "scope:3"),
            start=1,
        ):
            store.record(
                scope,
                make_marker(target_message_id=str(index)),
                timestamp=int(NOW) + index,
                now=NOW + index,
            )
        self.assertEqual(store.recent("scope:1", now=NOW + 10), [])
        self.assertEqual(len(store.recent("scope:2", now=NOW + 10)), 1)
        self.assertEqual(len(store.recent("scope:3", now=NOW + 10)), 1)

    def test_inject_appends_block_once(self) -> None:
        store = RecallContextStore()
        store.record(GROUP_SCOPE, make_marker(), timestamp=int(NOW), now=NOW)
        req = ProviderRequest(prompt="刚才撤回了什么", system_prompt="BASE PROMPT")
        self.assertTrue(
            inject_recent_recalls_into_request(
                req,
                GROUP_SCOPE,
                now=NOW + 1,
                store=store,
            )
        )
        self.assertIn("BASE PROMPT", req.system_prompt)
        self.assertIn("被撤回的原文内容", req.system_prompt)
        self.assertEqual(req.system_prompt.count(RECALL_CONTEXT_BLOCK_START), 1)
        first = req.system_prompt
        self.assertFalse(
            inject_recent_recalls_into_request(
                req,
                GROUP_SCOPE,
                now=NOW + 1,
                store=store,
            )
        )
        self.assertEqual(req.system_prompt, first)

    def test_inject_noop_when_nothing_recent(self) -> None:
        req = ProviderRequest(prompt="你好", system_prompt="BASE")
        self.assertFalse(
            inject_recent_recalls_into_request(
                req,
                GROUP_SCOPE,
                now=NOW,
                store=RecallContextStore(),
            )
        )
        self.assertEqual(req.system_prompt, "BASE")


GROUP_RECALL_RAW = {
    "content": {
        "value": '<sysmsg type="revokemsg"><revokemsg>'
        "<session>123@chatroom</session><newmsgid>998877</newmsgid>"
        '<replacemsg><![CDATA["张三" 撤回了一条消息]]></replacemsg>'
        "</revokemsg></sysmsg>"
    },
    "create_time": 1777600801,
    "id": 1,
    "new_id": 2,
    "room_id": "123@chatroom",
    "receiver": {"value": "wxid_bot"},
    "sender": {"value": "wxid_zhangsan"},
    "sender_name": "张三",
    "type": 10002,
}


class PluginRecallInjectionTests(unittest.TestCase):
    def setUp(self) -> None:
        default_recall_store().clear()
        self.plugin = WechatGolemPlugin(None)

    def tearDown(self) -> None:
        default_recall_store().clear()

    def test_plugin_injects_into_same_session_only(self) -> None:
        default_recall_store().record(
            GROUP_SCOPE,
            make_marker(),
            timestamp=1777600801,
        )
        req = ProviderRequest(prompt="刚才撤回了什么", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_recent_recalls(FakeEvent(GROUP_SCOPE), req)
        )
        self.assertIn("被撤回的原文内容", req.system_prompt)
        self.assertIn("操作者：张三", req.system_prompt)

        other_req = ProviderRequest(prompt="刚才撤回了什么", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_recent_recalls(FakeEvent(OTHER_SCOPE), other_req)
        )
        self.assertEqual(other_req.system_prompt, "BASE")

        foreign_req = ProviderRequest(prompt="hello", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_recent_recalls(
                FakeEvent(GROUP_SCOPE, platform_name="other_platform"),
                foreign_req,
            )
        )
        self.assertEqual(foreign_req.system_prompt, "BASE")

    def test_adapter_recall_is_visible_to_next_plugin_llm_request(self) -> None:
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
        origin = {
            "recalled_text": "撤回原文到达模型",
            "recalled_sender_id": "wxid_zhangsan",
            "recalled_sender_name": "张三",
            "recalled_message_type": "text",
            "recalled_at": "2026-05-01T10:00:00+08:00",
            "recalled_source": "memory_person",
        }
        with unittest.mock.patch(
            "plugins.wechat_golem.golem_adapter.lookup_recalled_message",
            return_value=origin,
        ):
            adapter._handle_raw(GROUP_RECALL_RAW)

        recall_event = queue.get_nowait()
        # 撤回事件本身仍然保持空消息链，不直接唤醒 LLM。
        self.assertEqual(recall_event.get_message_str(), "")
        self.assertEqual(recall_event.message_obj.message, [])
        stored = recent_recall_notices(GROUP_SCOPE)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["recalled_text"], "撤回原文到达模型")

        req = ProviderRequest(prompt="@机器人 刚才撤回了什么", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_recent_recalls(FakeEvent(GROUP_SCOPE), req)
        )
        self.assertIn("撤回原文到达模型", req.system_prompt)
        self.assertIn("操作者：张三", req.system_prompt)


if __name__ == "__main__":
    unittest.main()
