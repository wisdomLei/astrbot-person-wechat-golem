"""Golem 宿主能力：入站撤回、出站撤回/拍一拍，以及平台配置读取。

这里只放“平台适配器要提供给 AstrBot 宿主”的逻辑，不碰消息映射
（``golem_mapper``）和客户端发送方法（``golem_client``）。网络调用复用
``GolemClient._request_json``，避免在客户端里新增会与其它改动冲突的方法。
"""

from __future__ import annotations

import html
import json
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from astrbot import logger
from astrbot.api.message_components import Poke
from astrbot.api.platform import AstrBotMessage, Group, MessageMember, MessageType

from .golem_client import DEFAULT_BASE_URL
from .golem_mapper import member_name

# ---------------------------------------------------------------- 撤回事件

REVOKE_MESSAGE_TYPE = 10002
"""微信系统消息类型：撤回通知。Core 把它当成普通消息推过来。"""

_REVOKE_SYSMSG = re.compile(r"<sysmsg[^>]*type\s*=\s*[\"']revokemsg[\"']", re.IGNORECASE | re.DOTALL)
_REVOKE_NEW_ID = re.compile(r"<newmsgid>\s*(\d+)\s*</newmsgid>", re.IGNORECASE | re.DOTALL)
_REVOKE_REPLACE = re.compile(
    r"<replacemsg>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</replacemsg>",
    re.IGNORECASE | re.DOTALL,
)
_REVOKE_PREFIX_MAX = 128
"""群正文里发送者前缀的最大长度（与 golem_mapper 保持一致）。"""


def _revoke_operator_prefix(content: str) -> str:
    """取群撤回正文 ``<发送者>:\\n<sysmsg...`` 里的发送者。

    群消息的正文固定是 ``发送者:\\n正文``；撤回通知的正文则是
    ``发送者:\\n<sysmsg type="revokemsg">``。只接受冒号后紧跟换行（真实
    换行或字面量 ``\\n``）再接 ``<sysmsg`` 的形状，避免把普通正文里的
    ``注意: 你好`` 误当成操作人。
    """
    text = content.lstrip()
    colon = text.find(":")
    if colon <= 0 or colon > _REVOKE_PREFIX_MAX:
        return ""
    candidate = text[:colon].strip()
    if not candidate:
        return ""
    rest = text[colon + 1 :]
    if rest.startswith("\\n"):
        rest = rest[2:]
    elif rest.startswith("\r\n"):
        rest = rest[2:]
    elif rest[:1] in ("\n", "\r"):
        rest = rest[1:]
    else:
        return ""
    if not rest.lstrip().lower().startswith("<sysmsg"):
        return ""
    return candidate


def _resolve_revoke_operator(
    candidate: str,
    members: Mapping[str, Any] | None,
) -> tuple[str, str]:
    """把正文前缀解析成 ``(operator_id, operator_name)``。

    与 :mod:`golem_mapper` 的群成员解析保持一致：前缀命中成员表的
    ``username`` 时直接当身份；前缀是成员显示名（中文昵称/群名片）时反查
    出 username；wxid 前缀不需要成员表。都没命中就保留原文并记 debug，
    绝不抛异常。
    """
    info = members.get(candidate) if members else None
    if info is not None:
        return candidate, member_name(info) or candidate
    if candidate.lower().startswith("wxid_"):
        return candidate, ""
    if members:
        for username, value in members.items():
            name = member_name(value)
            if name and name == candidate:
                return username, candidate
    logger.debug(
        "wechat_golem: recall operator prefix %r not in member table; keeping as-is",
        candidate,
    )
    return candidate, candidate


def _string(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, Mapping):
        for key in ("value", "username", "wxid", "nickname", "name", "text", "content"):
            text = _string(value.get(key))
            if text:
                return text
    return ""


def _message_type(value: Any) -> int | None:
    if value is None:
        return None
    text = _string(value)
    if not text:
        return None
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def _content_text(raw: Mapping[str, Any]) -> str:
    """取出正文并反转义；兼容字符串、``{"value": ...}`` 和嵌套 JSON。"""
    value = raw.get("content")
    if value is None:
        value = raw.get("push_content")
    text = value if isinstance(value, str) else _string(value)
    if text:
        return html.unescape(text)
    if isinstance(value, (Mapping, list)):
        try:
            return html.unescape(json.dumps(value, ensure_ascii=False))
        except (TypeError, ValueError):
            return ""
    return ""


@dataclass(frozen=True)
class GolemRevokeNotice:
    """一条已识别的入站撤回通知。"""

    message_id: str
    target_message_id: str
    text: str
    sender_id: str
    sender_name: str
    receiver_id: str
    receiver_name: str
    room_id: str
    room_name: str
    timestamp: int
    member_revoke: bool
    """管理员撤回了别人的消息（微信提示语包含“成员消息”）。"""
    raw: dict[str, Any]

    @property
    def is_group(self) -> bool:
        return bool(self.room_id)


def parse_revoke_notice(
    raw: Mapping[str, Any],
    *,
    members: Mapping[str, Any] | None = None,
) -> GolemRevokeNotice | None:
    """识别 ``type=10002`` 的撤回通知；不是就返回 None。

    Core 不会发单独的 ``sync::recall`` 事件，撤回通知混在
    ``sync::new_message`` 里，正文是 ``<sysmsg type="revokemsg">``。

    ``members`` 是 ``username -> 显示名`` 的群成员表，用于把群正文前缀
    里的别名解析成成员身份；私聊撤回不需要它。
    """
    if not isinstance(raw, Mapping):
        return None
    if _message_type(raw.get("type")) != REVOKE_MESSAGE_TYPE:
        return None

    content = _content_text(raw)
    if not content or not _REVOKE_SYSMSG.search(content):
        return None

    target_match = _REVOKE_NEW_ID.search(content)
    if target_match is None:
        return None
    target_id = target_match.group(1)

    replace_match = _REVOKE_REPLACE.search(content)
    text = replace_match.group(1).strip() if replace_match else ""
    # 微信提示语里的引号常被 CDATA 包着，去掉首尾多余空白即可。
    member_revoke = "成员消息" in text

    sender_id = _string(raw.get("sender"))
    sender_name = _string(raw.get("sender_name"))
    member = raw.get("member")
    if isinstance(member, Mapping):
        sender_name = _string(member) or sender_name
        sender_id = _string(member.get("username")) or sender_id

    receiver_id = _string(raw.get("receiver"))
    receiver_name = _string(raw.get("receiver_name"))

    room_id = _string(raw.get("room_id"))
    if not room_id and "@chatroom" in receiver_id:
        room_id = receiver_id
    if not room_id and "@chatroom" in sender_id:
        room_id = sender_id

    room_name = _string(raw.get("room_name")) or _string(raw.get("chatroom_name"))
    if not room_name and room_id and receiver_id == room_id:
        room_name = receiver_name

    # 群消息的 sender 是房间号；真正的操作人只在正文前缀里：
    #   wxid_xxx:\n<sysmsg type="revokemsg">...
    # 私聊撤回没有前缀，保持原有行为（sender 就是对方 wxid）。
    if room_id:
        operator = _revoke_operator_prefix(content)
        if operator:
            sender_id, sender_name = _resolve_revoke_operator(operator, members)
        elif sender_name == room_id:
            sender_name = ""

    timestamp = 0
    raw_time = raw.get("create_time")
    if raw_time is not None:
        try:
            timestamp = int(float(_string(raw_time)))
        except (TypeError, ValueError):
            timestamp = 0
    if timestamp > 1_000_000_000_000:
        timestamp //= 1000

    new_id = _string(raw.get("new_id")) or _string(raw.get("newId"))
    core_id = _string(raw.get("id"))
    source_id = new_id or core_id or f"{sender_id}:{target_id}"
    conversation = room_id or sender_id or receiver_id
    message_id = f"recall:{conversation}:{target_id}:{source_id}"

    return GolemRevokeNotice(
        message_id=message_id,
        target_message_id=target_id,
        text=text,
        sender_id=sender_id,
        sender_name=sender_name,
        receiver_id=receiver_id,
        receiver_name=receiver_name,
        room_id=room_id,
        room_name=room_name,
        timestamp=timestamp,
        member_revoke=member_revoke,
        raw=dict(raw),
    )


def recall_session(
    notice: GolemRevokeNotice,
    *,
    account_id: str = "",
    self_id: str = "",
) -> tuple[MessageType, str]:
    """撤回通知对应的消息类型与会话 ID。

    ``account_id`` 是登录的微信 wxid（用于识别“自己撤回”）；没给时退回
    ``self_id``，与历史行为一致。``build_recall_message`` 与
    ``unified_msg_origin_for_recall`` 共用这份判断，避免 scope 和事件会话
    各算一套。
    """
    if notice.is_group:
        return MessageType.GROUP_MESSAGE, notice.room_id
    account = account_id or self_id
    if notice.sender_id and account and notice.sender_id == account:
        # 自己撤回：会话是接收者，不是发送者。
        return MessageType.FRIEND_MESSAGE, notice.receiver_id or notice.sender_id
    return MessageType.FRIEND_MESSAGE, notice.sender_id or notice.receiver_id


def unified_msg_origin_for_recall(
    notice: GolemRevokeNotice,
    *,
    platform_id: str,
    account_id: str = "",
    self_id: str = "",
) -> str:
    """撤回目标消息所在的 ``unified_msg_origin``。

    格式与 AstrBot ``MessageSession`` 一致：
    ``platform_id:message_type:session_id``，用于按会话隔离撤回上下文与适配器
    自身转发索引的 ``<hex(scope)>`` 目录。算不出会话时返回空串。
    """
    if notice is None or not platform_id:
        return ""
    message_type, session_id = recall_session(
        notice,
        account_id=account_id,
        self_id=self_id,
    )
    if not session_id:
        return ""
    return f"{platform_id}:{message_type.value}:{session_id}"


def build_recall_message(
    notice: GolemRevokeNotice,
    *,
    self_id: str,
    account_id: str = "",
    group_name: str | None = None,
    origin: Mapping[str, Any] | None = None,
) -> AstrBotMessage | None:
    """把撤回通知转成 AstrBot 能表达的事件。

    ``self_id`` 是 AstrBot 里的平台实例 ID；``account_id`` 是登录的微信
    wxid（用于识别“自己撤回”）。没给 ``account_id`` 时就按 ``self_id`` 判断。

    AstrBot 没有独立的“消息被撤回”事件类型，因此沿用 aiocqhttp 处理通知的
    惯例：消息链为空（不触发 LLM 回复），会话类型/会话 ID 保持正确，详细
    信息同时放在平台中立的 ``raw_message["archive_event"]``（供消息归档等
    通用消费者读取）与适配器自身兼容字段 ``raw_message["golem_event"]``，
    插件可通过 ``GolemMessageEvent.get_recall_notice()`` 读取。

    适配器不读取任何归档目录；``origin`` 仅为兼容旧调用保留，正常路径不传，
    此时 ``golem_event`` 的 ``recalled_*`` 为空、``recalled_source`` 为
    ``miss``。被撤回消息 ID 等字段放在 ``archive_event`` 里供上层消费者按需使用。
    """
    if notice is None:
        return None

    abm = AstrBotMessage()
    abm.self_id = self_id
    abm.message_str = ""
    abm.message = []
    abm.timestamp = notice.timestamp or int(time.time())

    abm.type, abm.session_id = recall_session(
        notice,
        account_id=account_id,
        self_id=self_id,
    )
    if notice.is_group:
        abm.group = Group(
            group_id=notice.room_id,
            group_name=notice.room_name or group_name or None,
        )
    else:
        abm.group = None

    if not abm.session_id:
        return None

    abm.message_id = notice.message_id
    abm.sender = MessageMember(
        user_id=notice.sender_id or abm.session_id,
        nickname=notice.sender_name or None,
    )

    recalled = {
        "recalled_text": "",
        "recalled_sender_id": "",
        "recalled_sender_name": "",
        "recalled_message_type": "",
        "recalled_at": "",
        "recalled_source": "miss",
    }
    if origin is not None:
        for key in recalled:
            recalled[key] = _string(origin.get(key))
        recalled["recalled_source"] = (
            _string(origin.get("recalled_source")) or "origin"
        )

    raw = dict(notice.raw)
    event_fields = {
        "kind": "recall",
        "target_message_id": notice.target_message_id,
        "text": notice.text,
        "operator_id": notice.sender_id,
        "operator_name": notice.sender_name,
        # 管理员撤回他人消息时微信只给出操作者，作者未知，留空而不是张冠李戴。
        "author_id": "" if notice.member_revoke else notice.sender_id,
        "author_name": "" if notice.member_revoke else notice.sender_name,
        "room_id": notice.room_id,
        "member_revoke": notice.member_revoke,
    }
    raw["archive_event"] = dict(event_fields)
    raw["golem_event"] = {**event_fields, **recalled}
    abm.raw_message = raw
    return abm


# ---------------------------------------------------------------- 拍一拍

def split_pokes(
    chain: Sequence[Any] | None,
) -> tuple[list[str] | None, list[Any] | None]:
    """把消息链里的 ``Poke`` 拆出来。

    返回 ``(目标列表, 剩余组件)``；没有 Poke 时目标为 ``None``。
    目标可能是空串，表示“由调用方按会话补默认目标”。
    """
    if not chain:
        return None, None
    targets: list[str] = []
    rest: list[Any] = []
    for component in chain:
        if isinstance(component, Poke):
            target = component.target_id()
            targets.append(str(target) if target else "")
            continue
        rest.append(component)
    if not targets:
        return None, list(chain)
    return targets, rest


def resolve_poke_targets(raw_targets: Iterable[str], receiver: str) -> list[str]:
    """补默认目标：私聊没写 id 就拍会话对端；群里没写 id 则忽略。"""
    receiver = (receiver or "").strip()
    fallback = "" if receiver.endswith("@chatroom") else receiver
    resolved: list[str] = []
    for target in raw_targets:
        text = (target or "").strip() or fallback
        if text and text not in resolved:
            resolved.append(text)
    return resolved


# ---------------------------------------------------------------- 出站能力

class GolemRevokeUnsupportedError(Exception):
    """缺少撤回所需的回执字段（client_id / create_time）。"""


class GolemHostActions:
    """撤回、拍一拍等宿主主动能力；网络层复用 ``GolemClient``。"""

    def __init__(self, client: Any) -> None:
        self.client = client

    async def _post(self, path: str, payload: Mapping[str, Any]) -> Any:
        request = getattr(self.client, "_request_json")
        # send=True：5xx/超时视为结果未知，调用方绝不能再试一次。
        return await request("POST", path, payload=dict(payload), send=True)

    async def pat(self, receiver: str, patted_username: str) -> Any:
        receiver = (receiver or "").strip()
        patted_username = (patted_username or "").strip()
        if not receiver or not patted_username:
            raise ValueError("pat needs receiver and patted_username")
        return await self._post(
            "/api/message/pat",
            {"receiver": receiver, "patted_username": patted_username},
        )

    async def revoke(
        self,
        receiver: str,
        new_id: int | str,
        *,
        client_id: int | str | None = None,
        create_time: int | str | None = None,
    ) -> Any:
        """撤回自己发出的消息。

        Core 的新接口只强制 ``new_id`` + ``receiver``，但微信侧要真正撤回
        还需要 ``client_id`` 和 ``create_time``（参考 relaybot 的实现）。
        适配器会从发送回执里取这两个值；取不到就不发请求，避免撤回失败。
        """
        receiver = (receiver or "").strip()
        new_id_int = _id_int(new_id)
        if not receiver or new_id_int <= 0:
            raise GolemRevokeUnsupportedError(
                "revoke needs receiver and a numeric new_id"
            )

        payload: dict[str, Any] = {"receiver": receiver, "new_id": new_id_int}
        client_id_int = _id_int(client_id)
        create_time_int = _id_int(create_time)
        if client_id_int <= 0 or create_time_int <= 0:
            raise GolemRevokeUnsupportedError(
                "revoke needs the stored client_id and create_time"
            )
        payload["client_id"] = client_id_int
        payload["create_time"] = create_time_int
        return await self._post("/api/message/revoke", payload)


# ---------------------------------------------------------------- 配置读取

DEFAULT_GROUP_INFO_CACHE_TTL_S = 300
DEFAULT_GROUP_PROFILE_CACHE_TTL_S = 600

_FALSE_TEXT = ("", "0", "false", "no", "off", "disabled")


def _as_bool(value: Any, default: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    if isinstance(value, (int, float)):
        return value != 0
    if isinstance(value, str):
        return value.strip().lower() not in _FALSE_TEXT
    return default


def _as_int(value: Any, default: int, *, minimum: int = 0) -> int:
    try:
        parsed = int(float(value))
    except (TypeError, ValueError):
        parsed = default
    return max(minimum, parsed)


def _id_int(value: Any) -> int:
    """转 int；优先按十进制整数解析，避免 17 位消息 ID 被 float 截断。"""
    text = _string(value)
    try:
        return int(text)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


@dataclass(frozen=True)
class GolemHostConfig:
    base_url: str = DEFAULT_BASE_URL
    token: str = ""
    token_file: str = ""
    group_info_cache_ttl_s: int = DEFAULT_GROUP_INFO_CACHE_TTL_S
    group_profile_cache_ttl_s: int = DEFAULT_GROUP_PROFILE_CACHE_TTL_S
    download_images: bool = True
    download_voice: bool = True
    download_video: bool = True
    download_files: bool = True
    forward_record_render: bool = True
    forward_record_max_items: int = 50
    forward_record_max_images: int = 6


def resolve_host_config(config: Mapping[str, Any] | None) -> GolemHostConfig:
    """把 WebUI/平台配置归一化成带默认值的配置对象。"""
    config = config or {}

    base_url = str(config.get("base_url") or DEFAULT_BASE_URL).strip().rstrip("/")
    token = str(config.get("token") or "").strip()
    token_file = str(config.get("token_file") or "").strip()

    return GolemHostConfig(
        base_url=base_url or DEFAULT_BASE_URL,
        token=token,
        token_file=token_file,
        group_info_cache_ttl_s=_as_int(
            config.get("group_info_cache_ttl_s"),
            DEFAULT_GROUP_INFO_CACHE_TTL_S,
        ),
        group_profile_cache_ttl_s=_as_int(
            config.get("group_profile_cache_ttl_s"),
            DEFAULT_GROUP_PROFILE_CACHE_TTL_S,
        ),
        download_images=_as_bool(config.get("download_images"), True),
        download_voice=_as_bool(config.get("download_voice"), True),
        download_video=_as_bool(config.get("download_video"), True),
        download_files=_as_bool(config.get("download_files"), True),
        forward_record_render=_as_bool(config.get("forward_record_render"), True),
        forward_record_max_items=_as_int(
            config.get("forward_record_max_items"), 50, minimum=1
        ),
        forward_record_max_images=_as_int(
            config.get("forward_record_max_images"), 6, minimum=0
        ),
    )
