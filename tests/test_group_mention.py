"""群聊 @ 成员：目录提示词、[@名字] 改写、AstrBot 分段回复交互与钩子。

所有成员名、群号都是合成占位符，不访问网络。
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("ASTRBOT_ROOT", tempfile.mkdtemp(prefix="astrbot-golem-test-"))

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _bootstrap import PLUGIN_ROOT, ensure_plugin_importable  # noqa: E402

ensure_plugin_importable()

from astrbot.api.event import MessageEventResult  # noqa: E402
from astrbot.api.message_components import At, AtAll, Plain, Reply  # noqa: E402
from astrbot.api.provider import ProviderRequest  # noqa: E402

from plugins.wechat_golem.golem_members import (  # noqa: E402
    GolemGroupProfile,
    GolemMember,
)
from plugins.wechat_golem.golem_mention import (  # noqa: E402
    PROMPT_BLOCK_START,
    build_member_directory_prompt,
    inject_member_directory,
    resolve_mention_target,
    rewrite_chain_mentions,
    unique_mention_labels,
)
from plugins.wechat_golem.golem_outbound_media import plan_outbound  # noqa: E402
from plugins.wechat_golem.main import WechatGolemPlugin  # noqa: E402

ROOM = "123@chatroom"

CATALOG = {
    "wxid_a": GolemMember("wxid_a", nickname="甲昵称", display_name="甲名片"),
    "wxid_b": GolemMember("wxid_b", nickname="乙"),
    "wxid_c": GolemMember("wxid_c", nickname="同名"),
    "wxid_s": GolemMember("wxid_s", nickname="同名"),
    "wxid_sender": GolemMember(
        "wxid_sender",
        nickname="原始昵称",
        display_name="群名片",
    ),
}

PROFILE = GolemGroupProfile(
    room_id=ROOM,
    name="测试群",
    members={
        "wxid_a": "甲名片",
        "wxid_b": "乙",
        "wxid_c": "同名",
        "wxid_s": "同名",
    },
    member_details=CATALOG,
)


class FakeDirectory:
    def __init__(
        self,
        profile: GolemGroupProfile | None = None,
        *,
        fetched: GolemGroupProfile | None = None,
        needs_refresh: bool = False,
    ) -> None:
        self.profile = profile
        self.fetched = fetched if fetched is not None else profile
        self.refresh_flag = needs_refresh
        self.cached_calls: list[str] = []
        self.profile_calls: list[tuple[str, str]] = []

    def cached_profile(self, room_id: str) -> GolemGroupProfile:
        self.cached_calls.append(room_id)
        return self.profile or GolemGroupProfile(room_id=room_id)

    def needs_refresh(self, room_id: str) -> bool:
        return self.refresh_flag

    async def group_profile(
        self,
        room_id: str,
        *,
        fallback_name: str = "",
        refresh: bool = False,
    ) -> GolemGroupProfile:
        self.profile_calls.append((room_id, fallback_name))
        if self.fetched is not None:
            self.profile = self.fetched
        return self.profile or GolemGroupProfile(room_id=room_id)

    def stats(self) -> dict:
        return {"rooms": 1}


class FakePlatform:
    def __init__(self, directory: FakeDirectory) -> None:
        self.directory = directory


class FakeEvent:
    def __init__(
        self,
        *,
        group_id: str = ROOM,
        platform_name: str = "wechat_golem",
        directory: FakeDirectory | None = None,
        result: MessageEventResult | None = None,
    ) -> None:
        self._group_id = group_id
        self._platform_name = platform_name
        self.platform = FakePlatform(directory) if directory is not None else None
        self._result = result
        self.unified_msg_origin = f"astrbot:GroupMessage:{group_id}" if group_id else "astrbot:FriendMessage:wxid_a"

    def get_platform_name(self) -> str:
        return self._platform_name

    def get_platform_id(self) -> str:
        return "test_adapter"

    def get_group_id(self) -> str:
        return self._group_id

    def get_result(self):
        return self._result

    def set_result(self, result) -> None:
        self._result = result


class MemberDirectoryPromptTests(unittest.TestCase):
    def test_prompt_dedupes_duplicate_names_with_suffix(self) -> None:
        block = build_member_directory_prompt(CATALOG)
        self.assertIn(PROMPT_BLOCK_START, block)
        self.assertIn("- 甲名片", block)
        self.assertIn("- 乙", block)
        # 两个成员都叫“同名”：追加序号后缀后仍列出，且互不相同。
        self.assertIn("- 同名（1）", block)
        self.assertIn("- 同名（2）", block)
        self.assertIn("[@名字]", block)

    def test_prompt_respects_member_and_char_limits(self) -> None:
        catalog = {
            f"u{index}": GolemMember(f"u{index}", nickname=f"成员{index}")
            for index in range(20)
        }
        block = build_member_directory_prompt(catalog, max_members=3)
        self.assertEqual(block.count("\n- "), 3)
        self.assertIn("另有 17 位成员未列出", block)

        short = build_member_directory_prompt(
            catalog,
            max_members=20,
            max_chars=320,
        )
        self.assertTrue(short)
        self.assertLessEqual(len(short), 320)

    def test_prompt_empty_when_no_usable_names(self) -> None:
        self.assertEqual(build_member_directory_prompt(None), "")
        self.assertEqual(build_member_directory_prompt({}), "")
        self.assertEqual(
            build_member_directory_prompt(
                {"u1": GolemMember("u1"), "u2": GolemMember("u2")}
            ),
            "",
        )

    def test_inject_is_idempotent(self) -> None:
        req = ProviderRequest(prompt="你好", system_prompt="BASE")
        self.assertTrue(inject_member_directory(req, CATALOG))
        first = req.system_prompt
        self.assertIn("BASE", first)
        self.assertIn("甲名片", first)
        self.assertFalse(inject_member_directory(req, CATALOG))
        self.assertEqual(req.system_prompt, first)


class MentionRewriteTests(unittest.TestCase):
    def test_marker_becomes_real_at_for_display_name_and_nickname(self) -> None:
        chain = [
            Plain("你好 [@甲名片]，看 [@乙] 和 [@查无此人] 还有 [@同名]")
        ]
        new_chain, changed = rewrite_chain_mentions(chain, CATALOG)
        self.assertTrue(changed)
        self.assertEqual(
            [type(item) for item in new_chain],
            [Plain, At, Plain, At, Plain],
        )
        first_at = new_chain[1]
        self.assertEqual((first_at.qq, first_at.name), ("wxid_a", "甲名片"))
        second_at = new_chain[3]
        self.assertEqual((second_at.qq, second_at.name), ("wxid_b", "乙"))
        # 名单外和重名保持原文，不能误 @。
        tail = new_chain[4].text
        self.assertIn("[@查无此人]", tail)
        self.assertIn("[@同名]", tail)

        plan = plan_outbound(new_chain, is_group=True, self_id="test_adapter")
        self.assertEqual(plan.segments[0].mentions, ("wxid_a", "wxid_b"))
        text = plan.segments[0].text
        self.assertIn("@甲名片", text)
        self.assertIn("@乙", text)
        self.assertIn("[@查无此人]", text)
        self.assertIn("[@同名]", text)

    def test_duplicate_name_suffix_marker_maps_to_correct_member(self) -> None:
        # 重名成员用带后缀的标签精确 @，映射回正确的 sender id，不串人。
        labels = unique_mention_labels(CATALOG)
        self.assertEqual(labels["wxid_c"], "同名（1）")
        self.assertEqual(labels["wxid_s"], "同名（2）")
        target = resolve_mention_target("同名（1）", CATALOG)
        self.assertIsNotNone(target)
        self.assertEqual((target.username, target.name), ("wxid_c", "同名"))

        new_chain, changed = rewrite_chain_mentions(
            [Plain("找 [@同名（1）] 和 [@同名（2）]")],
            CATALOG,
        )
        self.assertTrue(changed)
        self.assertEqual(
            [(item.qq, item.name) for item in new_chain if isinstance(item, At)],
            [("wxid_c", "同名"), ("wxid_s", "同名")],
        )

    def test_nickname_match_still_uses_display_name_in_at(self) -> None:
        new_chain, changed = rewrite_chain_mentions(
            [Plain("[@甲昵称] 你好")],
            CATALOG,
        )
        self.assertTrue(changed)
        self.assertEqual(
            [(item.qq, item.name) for item in new_chain if isinstance(item, At)],
            [("wxid_a", "甲名片")],
        )

    def test_ambiguous_and_unknown_names_are_left_untouched(self) -> None:
        for name in ("同名", "不存在", ""):
            with self.subTest(name=name):
                chain = [Plain(f"前 [@{name}] 后")]
                new_chain, changed = rewrite_chain_mentions(chain, CATALOG)
                self.assertFalse(changed)
                self.assertEqual(len(new_chain), 1)
                self.assertEqual(new_chain[0].text, chain[0].text)

    def test_empty_catalog_keeps_chain(self) -> None:
        chain = [Plain("[@甲名片]")]
        new_chain, changed = rewrite_chain_mentions(chain, None)
        self.assertFalse(changed)
        self.assertIs(new_chain[0], chain[0])
        self.assertIsNone(resolve_mention_target("甲名片", None))

    def test_at_without_name_is_filled_from_catalog(self) -> None:
        all_at = AtAll()
        chain = [
            At(qq="wxid_sender"),
            At(qq="wxid_x"),
            all_at,
            Plain("hi"),
        ]
        new_chain, changed = rewrite_chain_mentions(chain, CATALOG)
        self.assertTrue(changed)
        self.assertEqual(
            (new_chain[0].qq, new_chain[0].name),
            ("wxid_sender", "群名片"),
        )
        # 目录里找不到、以及 @所有人，保持原样。
        self.assertFalse(new_chain[1].name)
        self.assertIs(new_chain[2], all_at)

    def test_existing_at_name_is_not_overwritten(self) -> None:
        chain = [At(qq="wxid_a", name="自定义")]
        new_chain, changed = rewrite_chain_mentions(chain, CATALOG)
        self.assertFalse(changed)
        self.assertEqual(new_chain[0].name, "自定义")

    def test_marker_across_newlines_emits_at_once(self) -> None:
        chain = [Plain("前\n[@甲名片]\n后")]
        new_chain, changed = rewrite_chain_mentions(chain, CATALOG)
        self.assertTrue(changed)
        plan = plan_outbound(new_chain, is_group=True)
        self.assertEqual(plan.segments[0].text.count("@甲名片"), 1)
        self.assertEqual(plan.segments[0].mentions, ("wxid_a",))


DEFAULT_SPLIT_REGEX = (
    r"(?>“[^”]*”|\[[^\]]*\]|「[^」]*」|（[^）]*）|[^。])*?。|[\s\S]+\Z"
)
DEFAULT_CLEANUP_RULE = r"[。.]+(?=\s*\Z)"


def simulate_astrbot_segmented_sends(chain: list) -> list[list]:
    """复刻 AstrBot 4.30.4 ResultDecorate 分段 + Respond 头部提取。"""
    split_chain: list = []
    for component in chain:
        if isinstance(component, Plain) and len(component.text) <= 150:
            segments = re.findall(
                DEFAULT_SPLIT_REGEX,
                component.text,
                re.DOTALL | re.MULTILINE,
            )
            if not segments:
                split_chain.append(component)
                continue
            for segment in segments:
                segment = re.sub(DEFAULT_CLEANUP_RULE, "", segment).strip()
                if segment:
                    split_chain.append(Plain(segment))
        else:
            split_chain.append(component)

    headers = [item for item in split_chain if isinstance(item, (Reply, At))]
    remaining = [
        item for item in split_chain if not isinstance(item, (Reply, At))
    ]
    sends: list[list] = []
    first = True
    for item in remaining:
        if first:
            sends.append([*headers, item])
            first = False
        else:
            sends.append([item])
    return sends


class SegmentedReplyInteractionTests(unittest.TestCase):
    def test_segmented_reply_keeps_at_once_and_attaches_as_header(self) -> None:
        decorated, changed = rewrite_chain_mentions(
            [Plain("第一句。\n[@甲名片]\n第二句。")],
            CATALOG,
        )
        self.assertTrue(changed)
        sends = simulate_astrbot_segmented_sends(decorated)
        self.assertEqual(len(sends), 2)

        plans = [
            plan_outbound(send, is_group=True, self_id="test_adapter")
            for send in sends
        ]
        first_text = plans[0].segments[0].text
        second_text = plans[1].segments[0].text
        self.assertEqual(plans[0].segments[0].mentions, ("wxid_a",))
        self.assertEqual(plans[1].segments[0].mentions, ())
        self.assertIn("@甲名片", first_text)
        self.assertNotIn("@甲名片", second_text)
        joined = first_text + second_text
        self.assertEqual(joined.count("@甲名片"), 1)
        self.assertIn("第一句", joined)
        self.assertIn("第二句", joined)

    def test_reply_at_head_is_kept_with_header_once(self) -> None:
        decorated, changed = rewrite_chain_mentions(
            [Reply(id="99"), Plain("前文\n[@甲名片]\n后文。")],
            CATALOG,
        )
        self.assertTrue(changed)
        sends = simulate_astrbot_segmented_sends(decorated)
        self.assertEqual(len(sends), 2)

        first_plan = plan_outbound(
            sends[0],
            is_group=True,
            self_id="test_adapter",
            self_wxid="wxid_bot",
        )
        second_plan = plan_outbound(
            sends[1],
            is_group=True,
            self_id="test_adapter",
            self_wxid="wxid_bot",
        )
        quote = first_plan.segments[0]
        self.assertEqual(quote.kind, "quote")
        self.assertEqual(quote.refer_id, 99)
        self.assertEqual(quote.mentions, ("wxid_a",))
        self.assertIn("@甲名片", quote.text)
        self.assertEqual(
            [segment.kind for segment in second_plan.segments],
            ["text"],
        )
        self.assertNotIn("@甲名片", second_plan.segments[0].text)
        total = quote.text + second_plan.segments[0].text
        self.assertEqual(total.count("@甲名片"), 1)


class PluginHookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.plugin = WechatGolemPlugin(None)

    def test_llm_hook_injects_directory_only_for_group(self) -> None:
        directory = FakeDirectory(PROFILE)
        req = ProviderRequest(prompt="你好", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_group_members(
                FakeEvent(directory=directory),
                req,
            )
        )
        self.assertIn("甲名片", req.system_prompt)
        self.assertIn("乙", req.system_prompt)
        self.assertIn("同名（1）", req.system_prompt)
        self.assertIn("同名（2）", req.system_prompt)
        self.assertNotIn("- 同名\n", req.system_prompt)
        self.assertEqual(directory.cached_calls, [ROOM])

        private_req = ProviderRequest(prompt="你好", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_group_members(
                FakeEvent(group_id="", directory=directory),
                private_req,
            )
        )
        self.assertEqual(private_req.system_prompt, "BASE")

        other_req = ProviderRequest(prompt="你好", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_group_members(
                FakeEvent(
                    platform_name="other_platform",
                    directory=directory,
                ),
                other_req,
            )
        )
        self.assertEqual(other_req.system_prompt, "BASE")

    def test_llm_hook_refreshes_stale_profile(self) -> None:
        fetched = GolemGroupProfile(
            room_id=ROOM,
            name="测试群",
            members={"wxid_sender": "群名片"},
            member_details={
                "wxid_sender": GolemMember(
                    "wxid_sender",
                    nickname="原始昵称",
                    display_name="群名片",
                )
            },
        )
        directory = FakeDirectory(
            GolemGroupProfile(room_id=ROOM),
            fetched=fetched,
            needs_refresh=True,
        )
        req = ProviderRequest(prompt="你好", system_prompt="BASE")
        asyncio.run(
            self.plugin.inject_group_members(
                FakeEvent(directory=directory),
                req,
            )
        )
        self.assertEqual(directory.profile_calls, [(ROOM, "")])
        self.assertIn("群名片", req.system_prompt)

    def test_decorating_hook_rewrites_markers_and_skips_private(self) -> None:
        directory = FakeDirectory(PROFILE)
        result = MessageEventResult().message("你好 [@甲名片]")
        event = FakeEvent(directory=directory, result=result)
        asyncio.run(self.plugin.decorate_group_mentions(event))
        chain = event.get_result().chain
        self.assertEqual(
            [type(item) for item in chain],
            [Plain, At],
        )
        self.assertEqual((chain[1].qq, chain[1].name), ("wxid_a", "甲名片"))

        private_result = MessageEventResult().message("你好 [@甲名片]")
        private_event = FakeEvent(
            group_id="",
            directory=directory,
            result=private_result,
        )
        asyncio.run(self.plugin.decorate_group_mentions(private_event))
        self.assertEqual(
            [type(item) for item in private_event.get_result().chain],
            [Plain],
        )

    def test_decorating_hook_without_catalog_keeps_plain_text(self) -> None:
        directory = FakeDirectory(GolemGroupProfile(room_id=ROOM))
        result = MessageEventResult().message("你好 [@甲名片]")
        event = FakeEvent(directory=directory, result=result)
        asyncio.run(self.plugin.decorate_group_mentions(event))
        chain = event.get_result().chain
        self.assertEqual(len(chain), 1)
        self.assertEqual(chain[0].text, "你好 [@甲名片]")


if __name__ == "__main__":
    unittest.main()
