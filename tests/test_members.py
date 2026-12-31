"""golem_members 单测：缓存命中/过期/失败退避与群资料解析。"""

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

from plugins.wechat_golem.golem_members import (  # noqa: E402
    GolemMember,
    GolemMemberDirectory,
    parse_group_info,
    parse_member_catalog,
    parse_member_list,
)


class FakeClock:
    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class FakeClient:
    def __init__(
        self,
        *,
        contacts: dict | None = None,
        members: dict | None = None,
        info: dict | None = None,
        contact_error: Exception | None = None,
        members_error: Exception | None = None,
        info_error: Exception | None = None,
    ) -> None:
        self.contacts = contacts or {}
        self.members = members
        self.info = info
        self.contact_error = contact_error
        self.members_error = members_error
        self.info_error = info_error
        self.calls: list[tuple[str, str]] = []

    async def get_contact_details(self, usernames, *, timeout=None):
        self.calls.append(("contact", ",".join(usernames)))
        if self.contact_error is not None:
            raise self.contact_error
        return {name: self.contacts[name] for name in usernames if name in self.contacts}

    async def _request_json(self, method, path, *, params=None, payload=None, timeout=None, send=False):
        self.calls.append((method, path))
        if "/members/" in path:
            if self.members_error is not None:
                raise self.members_error
            return self.members
        if "/info/" in path:
            if self.info_error is not None:
                raise self.info_error
            return self.info
        raise AssertionError(f"unexpected path {path}")


ROOM = "123@chatroom"

CONTACT_OK = {
    ROOM: {
        "display_name": "测试群",
        "nickname": "测试群昵称",
        "remark": "备注",
        "members": {"wxid_a": "阿甲", "zhangsan": "张三"},
    }
}

MEMBERS_OK = {
    "result": {
        "count": 3,
        "list": [
            {"username": "wxid_a", "display_name": "阿甲（群名片）", "nickname": "甲"},
            {"username": "wxid_b", "nickname": "乙"},
            {"username": "wxid_c"},
        ],
    }
}

INFO_OK = {"announcement": {"value": "群公告正文"}, "status": 1}


def make_directory(client, clock, **kwargs) -> GolemMemberDirectory:
    return GolemMemberDirectory(
        client,
        ttl_s=kwargs.pop("ttl_s", 600),
        failure_ttl_s=kwargs.pop("failure_ttl_s", 60),
        clock=clock,
        **kwargs,
    )


class ContactCacheTests(unittest.TestCase):
    def test_contact_for_parses_name_and_members_then_hits_cache(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK)
        directory = make_directory(client, clock)

        name, members = asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(name, "测试群")
        self.assertEqual(members, {"wxid_a": "阿甲", "zhangsan": "张三"})

        # 600 秒内再取一次，不应再请求 Core。
        clock.now += 599
        name2, members2 = asyncio.run(directory.contact_for(ROOM))
        self.assertEqual((name2, members2), (name, members))
        self.assertEqual(len(client.calls), 1)

    def test_contact_cache_expires_after_ttl(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK)
        directory = make_directory(client, clock)

        asyncio.run(directory.contact_for(ROOM))
        clock.now += 601
        asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(len(client.calls), 2)

    def test_contact_failure_backs_off_60s(self) -> None:
        clock = FakeClock()
        client = FakeClient(contact_error=RuntimeError("core down"))
        directory = make_directory(client, clock)

        self.assertEqual(asyncio.run(directory.contact_for(ROOM)), ("", {}))
        clock.now += 30
        self.assertEqual(asyncio.run(directory.contact_for(ROOM)), ("", {}))
        self.assertEqual(len(client.calls), 1)

        clock.now += 31
        asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(len(client.calls), 2)

    def test_empty_member_table_uses_short_ttl_but_keeps_name(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts={ROOM: {"display_name": "空成员群"}})
        directory = make_directory(client, clock)

        name, members = asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(name, "空成员群")
        self.assertEqual(members, {})

        clock.now += 30
        asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(len(client.calls), 1)

        clock.now += 31
        asyncio.run(directory.contact_for(ROOM))
        self.assertEqual(len(client.calls), 2)

    def test_empty_room_is_noop(self) -> None:
        clock = FakeClock()
        client = FakeClient()
        directory = make_directory(client, clock)
        self.assertEqual(asyncio.run(directory.contact_for("  ")), ("", {}))
        self.assertEqual(client.calls, [])


class GroupProfileTests(unittest.TestCase):
    def test_group_profile_merges_contacts_members_and_announcement(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))

        self.assertEqual(profile.room_id, ROOM)
        self.assertEqual(profile.name, "测试群")
        self.assertEqual(profile.member_count, 3)
        self.assertEqual(profile.announcement, "群公告正文")
        # 成员接口的资料覆盖 contact/detail，缺失字段回退 username。
        self.assertEqual(profile.members["wxid_a"], "阿甲（群名片）")
        self.assertEqual(profile.members["wxid_b"], "乙")
        self.assertEqual(profile.members["wxid_c"], "wxid_c")
        # 成员表里没有的旧成员保留。
        self.assertEqual(profile.members["zhangsan"], "张三")
        self.assertEqual(
            [call[0] for call in client.calls],
            ["contact", "GET", "GET"],
        )

        # 完整资料在 TTL 内不再请求。
        again = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(again, profile)
        self.assertEqual(len(client.calls), 3)

    def test_group_profile_uses_fallback_name_and_member_count_fallback(self) -> None:
        clock = FakeClock()
        client = FakeClient(
            contacts={ROOM: {"members": {"wxid_a": "阿甲"}}},
            members=None,
            info=None,
        )
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM, fallback_name="入站群名"))
        self.assertEqual(profile.name, "入站群名")
        # 成员接口没给 count 时用成员表长度兜底。
        self.assertEqual(profile.member_count, 1)
        self.assertEqual(profile.members, {"wxid_a": "阿甲"})

    def test_group_profile_member_count_falls_back_to_member_list(self) -> None:
        clock = FakeClock()
        client = FakeClient(
            contacts={ROOM: {"display_name": "群", "members": {"a": "A", "b": "B"}}},
            info={},
        )
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(profile.member_count, 2)
        self.assertEqual(profile.announcement, "")

    def test_group_profile_all_requests_fail_returns_fallback_with_backoff(self) -> None:
        clock = FakeClock()
        client = FakeClient(
            contact_error=RuntimeError("contact down"),
            members_error=RuntimeError("members down"),
            info_error=RuntimeError("info down"),
        )
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM, fallback_name="旧群名"))
        self.assertEqual(profile.name, "旧群名")
        self.assertEqual(profile.members, {})
        self.assertIsNone(profile.member_count)
        self.assertEqual(len(client.calls), 3)

        clock.now += 30
        asyncio.run(directory.group_profile(ROOM, fallback_name="旧群名"))
        self.assertEqual(len(client.calls), 3)

        clock.now += 31
        asyncio.run(directory.group_profile(ROOM, fallback_name="旧群名"))
        self.assertEqual(len(client.calls), 6)

    def test_group_profile_skips_group_endpoints_for_non_chatroom(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts={"wxid_x": {"display_name": "好友"}})
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile("wxid_x"))
        self.assertEqual(profile.name, "好友")
        self.assertEqual([call[0] for call in client.calls], ["contact"])

    def test_group_profile_optional_endpoint_failure_uses_short_ttl(self) -> None:
        clock = FakeClock()
        client = FakeClient(
            contacts=CONTACT_OK,
            members_error=RuntimeError("members down"),
            info=INFO_OK,
        )
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(profile.name, "测试群")
        self.assertEqual(profile.announcement, "群公告正文")
        self.assertEqual(len(client.calls), 3)

        clock.now += 30
        asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(len(client.calls), 3)

        clock.now += 31
        asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(len(client.calls), 6)

    def test_invalidate_forces_refetch(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        asyncio.run(directory.group_profile(ROOM))
        directory.invalidate(ROOM)
        asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(len(client.calls), 6)

    def test_member_table_uses_contact_cache(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK)
        directory = make_directory(client, clock)

        self.assertEqual(
            asyncio.run(directory.member_table(ROOM)),
            {"wxid_a": "阿甲", "zhangsan": "张三"},
        )
        self.assertEqual(asyncio.run(directory.member_table(ROOM))["wxid_a"], "阿甲")
        self.assertEqual(len(client.calls), 1)


class ParsingTests(unittest.TestCase):
    def test_parse_member_list_new_shape(self) -> None:
        count, members = parse_member_list(MEMBERS_OK)
        self.assertEqual(count, 3)
        self.assertEqual(members["wxid_a"], "阿甲（群名片）")
        self.assertEqual(members["wxid_b"], "乙")
        self.assertEqual(members["wxid_c"], "wxid_c")

    def test_parse_member_list_old_shape(self) -> None:
        data = {
            "member_count": 2,
            "member_list": [
                {"username": "a", "nickname": {"value": "甲"}},
                {"username": {"value": "b"}, "display_name": "乙"},
            ],
        }
        count, members = parse_member_list(data)
        self.assertEqual(count, 2)
        self.assertEqual(members, {"a": "甲", "b": "乙"})

    def test_parse_member_list_ignores_bad_input(self) -> None:
        self.assertEqual(parse_member_list(None), (None, {}))
        self.assertEqual(parse_member_list({"result": {"list": [1, None]}}), (None, {}))

    def test_parse_member_catalog_keeps_display_name_and_nickname_apart(self) -> None:
        count, catalog = parse_member_catalog(
            {
                "result": {
                    "count": 4,
                    "list": [
                        {
                            "username": "wxid_a",
                            "display_name": "甲名片",
                            "nickname": "甲昵称",
                        },
                        {"username": "wxid_b", "nickname": "乙昵称"},
                        {"username": "wxid_c"},
                        {
                            "username": "wxid_a",
                            "display_name": "甲名片重复",
                            "nickname": "甲昵称",
                        },
                    ],
                }
            }
        )
        self.assertEqual(count, 4)
        self.assertEqual(
            catalog["wxid_a"],
            GolemMember(
                username="wxid_a",
                nickname="甲昵称",
                display_name="甲名片重复",
            ),
        )
        self.assertEqual(catalog["wxid_b"].display_name, "")
        self.assertEqual(catalog["wxid_b"].nickname, "乙昵称")
        self.assertEqual(catalog["wxid_c"].preferred_name, "wxid_c")
        self.assertEqual(catalog["wxid_c"].mention_name, "")

    def test_group_profile_keeps_member_details(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))

        self.assertEqual(
            profile.member_details["wxid_a"],
            GolemMember(
                username="wxid_a",
                nickname="甲",
                display_name="阿甲（群名片）",
            ),
        )
        # 只有昵称的成员：display_name 保持为空，不能把昵称当群名片。
        self.assertEqual(profile.member_details["wxid_b"].display_name, "")
        self.assertEqual(profile.member_details["wxid_b"].nickname, "乙")
        self.assertEqual(profile.display_name_for("wxid_a"), "阿甲（群名片）")
        self.assertEqual(profile.display_name_for("wxid_b"), "")
        self.assertEqual(profile.display_name_for("missing"), "")
        # contact/detail 里的旧成员仍保留昵称。
        self.assertEqual(profile.member_details["zhangsan"].nickname, "张三")
        self.assertEqual(profile.member_details["zhangsan"].display_name, "")

    def test_cached_profile_and_needs_refresh_follow_cache_ttl(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        self.assertTrue(directory.needs_refresh(ROOM))
        self.assertEqual(directory.cached_profile(ROOM).members, {})

        profile = asyncio.run(directory.group_profile(ROOM))
        self.assertFalse(directory.needs_refresh(ROOM))
        self.assertEqual(directory.cached_profile(ROOM), profile)

        clock.now += 601
        self.assertTrue(directory.needs_refresh(ROOM))
        # 过期后不先 pop：stale 资料继续可读，且单纯读取不会请求 Core。
        self.assertEqual(directory.cached_profile(ROOM), profile)
        self.assertEqual(directory.cached_profile(ROOM).members["wxid_a"], "阿甲（群名片）")
        self.assertEqual(directory.stats()["rooms"], 1)
        self.assertEqual(len(client.calls), 3)

    def test_group_profile_refreshes_after_ttl_and_replaces_atomically(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        first = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(first.name, "测试群")

        client.contacts = {
            ROOM: {
                "display_name": "新群名",
                "members": {"wxid_a": "新甲", "zhangsan": "张三"},
            }
        }
        clock.now += 601
        refreshed = asyncio.run(directory.group_profile(ROOM))

        self.assertEqual(refreshed.name, "新群名")
        self.assertEqual(refreshed.members["wxid_a"], "阿甲（群名片）")
        self.assertEqual(directory.cached_profile(ROOM), refreshed)
        self.assertEqual(len(client.calls), 6)

    def test_refresh_failure_keeps_stale_profile(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))
        clock.now += 601
        client.contact_error = RuntimeError("contact down")
        client.members_error = RuntimeError("members down")
        client.info_error = RuntimeError("info down")

        kept = asyncio.run(directory.group_profile(ROOM, fallback_name="兜底群名"))
        self.assertEqual(kept.name, "测试群")
        self.assertEqual(kept.members, profile.members)
        self.assertEqual(kept.member_details, profile.member_details)
        self.assertEqual(directory.cached_profile(ROOM).members, profile.members)
        self.assertEqual(len(client.calls), 6)

        # 失败后进入短退避：30 秒内不重复打 Core，到期后再试。
        clock.now += 30
        asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(len(client.calls), 6)
        clock.now += 31
        asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(len(client.calls), 9)

    def test_partial_refresh_failure_keeps_previous_display_names(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))
        clock.now += 601
        # 成员接口失败，只剩 contact/detail 的昵称表：不能冲掉群名片。
        client.contacts = {
            ROOM: {
                "display_name": "新群名",
                "members": {"wxid_a": "阿甲新昵称"},
            }
        }
        client.members_error = RuntimeError("members down")
        client.info_error = RuntimeError("info down")

        refreshed = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(refreshed.name, "新群名")
        self.assertEqual(refreshed.members["wxid_a"], "阿甲（群名片）")
        self.assertEqual(refreshed.display_name_for("wxid_a"), "阿甲（群名片）")
        self.assertEqual(refreshed.member_details["wxid_a"].nickname, "阿甲新昵称")
        # 旧目录里其它成员仍保留。
        self.assertEqual(refreshed.members["wxid_b"], "乙")
        self.assertEqual(refreshed.members["wxid_c"], "wxid_c")
        self.assertEqual(refreshed.members["zhangsan"], "张三")
        self.assertEqual(directory.cached_profile(ROOM), refreshed)
        self.assertEqual(profile.members["wxid_a"], "阿甲（群名片）")

    def test_empty_refresh_does_not_overwrite_good_catalog(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK, members=MEMBERS_OK, info=INFO_OK)
        directory = make_directory(client, clock)

        profile = asyncio.run(directory.group_profile(ROOM))
        clock.now += 601
        client.contacts = {ROOM: {"display_name": "空群名"}}
        client.members = {"result": {"list": []}}
        client.info = {}

        refreshed = asyncio.run(directory.group_profile(ROOM))
        self.assertEqual(refreshed.name, "空群名")
        self.assertEqual(refreshed.members, profile.members)
        self.assertEqual(directory.cached_profile(ROOM).members, profile.members)

    def test_contact_for_refresh_failure_keeps_stale_contact(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK)
        directory = make_directory(client, clock)

        name, members = asyncio.run(directory.contact_for(ROOM))
        clock.now += 601
        client.contact_error = RuntimeError("core down")
        name2, members2 = asyncio.run(directory.contact_for(ROOM))
        self.assertEqual((name2, members2), (name, members))
        self.assertEqual(directory.cached_profile(ROOM).members, members)
        self.assertEqual(len(client.calls), 2)

    def test_contact_for_cache_still_needs_full_profile_refresh(self) -> None:
        clock = FakeClock()
        client = FakeClient(contacts=CONTACT_OK)
        directory = make_directory(client, clock)

        asyncio.run(directory.contact_for(ROOM))
        cached = directory.cached_profile(ROOM)
        self.assertEqual(cached.members["wxid_a"], "阿甲")
        # contact/detail 没有群名片，而且不是完整资料，应触发群资料刷新。
        self.assertEqual(cached.member_details["wxid_a"].display_name, "")
        self.assertTrue(directory.needs_refresh(ROOM))

    def test_parse_group_info_unwraps_announcement(self) -> None:
        self.assertEqual(parse_group_info(INFO_OK), ("群公告正文", 1))
        self.assertEqual(parse_group_info({"announcement": "纯文本"}), ("纯文本", None))
        self.assertEqual(parse_group_info(None), ("", None))


if __name__ == "__main__":
    unittest.main()
