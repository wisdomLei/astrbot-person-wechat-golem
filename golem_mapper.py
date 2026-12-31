"""Golem Core JSON <-> AstrBot 消息组件之间的映射。

本模块只做纯数据转换，不发起网络请求，方便单独测试。协议字段的兼容写法
参考了 relaybot 的 Go 适配器（core/client.go 的 parseIncoming）。

P0 只处理文本消息（type=1）；其他类型一律返回 None，由适配器记录并丢弃。
"""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from astrbot.api.message_components import At, Plain
from astrbot.api.platform import (
    AstrBotMessage,
    Group,
    MessageMember,
    MessageType,
)

TEXT_MESSAGE_TYPE = 1
"""Golem 的文本消息类型。"""

SENDER_PLACEHOLDER = "某群友"
"""解析不到真实显示名（或只拿到 wxid）时使用的占位名，绝不把 wxid 当显示名。"""


def _is_wxid_like(value: str) -> bool:
    """是否形如微信账号 ID（``wxid_...``，大小写不敏感）。"""
    return str(value or "").strip().lower().startswith("wxid_")


def _safe_sender_name(name: str, sender_id: str) -> str:
    """确保发送者显示名不是空、不是 sender_id、也不是 wxid 原始账号。"""
    candidate = str(name or "").strip()
    if not candidate:
        return SENDER_PLACEHOLDER
    if _is_wxid_like(candidate):
        return SENDER_PLACEHOLDER
    if sender_id and candidate == str(sender_id).strip():
        return SENDER_PLACEHOLDER
    return candidate


def _prefix_is_group_style(content: str) -> bool:
    """WeChat 群正文的发送者前缀固定写成 ``昵称:\\n正文``。

    普通聊天里的 ``注意: 你好`` 冒号后是空格，不能当成发送者前缀。这个
    区分很关键：否则会把正常文本吃掉，或者把私聊误判成群聊。
    """
    colon = content.find(":")
    if colon <= 0 or colon > 128:
        return False
    after = content[colon + 1 :]
    return after.startswith(("\n", "\r\n", "\r"))


def _looks_like_alias(candidate: str) -> bool:
    """群昵称/成员别名：不含空白和控制字符，长度合理。"""
    if not candidate or len(candidate) > 64:
        return False
    if any(char.isspace() for char in candidate):
        return False
    return not any(char in "<>\"'" for char in candidate)


def unwrap_string(value: Any) -> str:
    """把 Golem 的字符串包装（str / {"value": ...} / 数字）统一成 str。"""
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, Mapping):
        for key in (
            "value",
            "username",
            "wxid",
            "nickname",
            "name",
            "display_name",
            "text",
            "content",
        ):
            text = unwrap_string(value.get(key))
            if text:
                return text
    return ""


def _name_of(value: Any) -> str:
    """提取显示名，优先昵称而不是账号。"""
    if isinstance(value, Mapping):
        for key in ("display_name", "nickname", "remark", "name"):
            text = unwrap_string(value.get(key))
            if text:
                return text
        return ""
    return unwrap_string(value)


def _id_of(value: Any) -> str:
    """提取账号/ID，优先 username/wxid。"""
    if isinstance(value, Mapping):
        for key in ("username", "wxid", "id", "value"):
            text = unwrap_string(value.get(key))
            if text:
                return text
        return ""
    return unwrap_string(value)


def _int_of(value: Any) -> int:
    text = unwrap_string(value)
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _timestamp_of(value: Any) -> int:
    """把 create_time 归一化成秒级时间戳。"""
    parsed = _int_of(value)
    if parsed <= 0:
        return 0
    if parsed > 1_000_000_000_000:
        return parsed // 1000
    return parsed


def message_type_of(value: Any) -> int | None:
    """解析 type 字段；缺省视为文本（与 Go 适配器一致）。"""
    if value is None:
        return None
    text = unwrap_string(value).lower()
    if text in ("", "text"):
        return TEXT_MESSAGE_TYPE
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return None


def split_sender_prefix(body: str) -> tuple[str, str, bool]:
    """拆分 "账号: 正文" 形式。返回 (正文, 候选账号, 是否命中)。"""
    colon = body.find(":")
    if colon <= 0 or colon > 128:
        return body, "", False
    candidate = body[:colon].strip()
    after = body[colon + 1 :]
    if not after or after[0] not in " \t\n\r":
        return body, "", False
    rest = after.strip()
    if not rest:
        return body, "", False
    return rest, candidate, True


def looks_like_bridge_account(candidate: str) -> bool:
    """桥接账号（如 qq_10580）的保守判定：ASCII、无空格、至少一个数字。"""
    if not candidate or len(candidate) > 64:
        return False
    has_digit = False
    for char in candidate:
        if char.isascii() and (char.isalpha() or char in "_-."):
            continue
        if char.isdigit() and char.isascii():
            has_digit = True
            continue
        if char == "@":
            continue
        return False
    return has_digit


@dataclass(frozen=True)
class GolemInbound:
    """一条已完成字段归一化的 Golem 入站消息。"""

    message_type: int | None
    content: str
    sender_id: str
    sender_name: str
    receiver_id: str
    receiver_name: str
    room_id: str
    room_name: str
    timestamp: int
    message_id: str
    new_id: str
    core_id: str
    raw: dict[str, Any]

    @property
    def is_group(self) -> bool:
        return bool(self.room_id)


def _fallback_message_id(raw: Mapping[str, Any]) -> str:
    encoded = json.dumps(
        dict(raw),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return "raw:" + hashlib.sha256(encoded).hexdigest()[:16]


def _member_name(info: Any) -> str:
    """成员列表里的显示名：字符串直接用，对象优先群名片再昵称。"""
    if isinstance(info, str):
        return info.strip()
    if isinstance(info, Mapping):
        for key in ("display_name", "nickname", "remark"):
            text = unwrap_string(info.get(key))
            if text:
                return text
    return ""


def _catalog_names(info: Any) -> tuple[str, str]:
    """成员目录对象的 (群名片, 昵称)；兼容 dataclass 和 mapping。"""
    if info is None:
        return "", ""
    if isinstance(info, Mapping):
        return (
            unwrap_string(info.get("display_name")),
            unwrap_string(info.get("nickname")),
        )
    return (
        unwrap_string(getattr(info, "display_name", "")),
        unwrap_string(getattr(info, "nickname", "")),
    )


def _resolve_room(
    raw: Mapping[str, Any],
    sender_id: str,
    receiver_id: str,
    receiver_name: str,
) -> tuple[str, str]:
    """从原始消息字段解析群 ID 与群名（parse_inbound 与快速提示共用）。"""
    room_id = unwrap_string(raw.get("room_id"))
    if not room_id and "@chatroom" in receiver_id:
        room_id = receiver_id
    if not room_id and "@chatroom" in sender_id:
        room_id = sender_id

    room_name = unwrap_string(raw.get("room_name")) or unwrap_string(
        raw.get("chatroom_name")
    )
    if not room_name and room_id and receiver_id == room_id:
        # Core 在群消息里把群名放在 receiver_name；它也是群昵称的唯一来源。
        room_name = receiver_name
    return room_id, room_name


def inbound_room_hint(raw: Mapping[str, Any]) -> tuple[str, str]:
    """轻量取得入站消息的 (room_id, room_name)，不解析正文前缀。

    用于 SSE 消费循环在完整 ``parse_inbound`` 之前查群成员缓存，从而只解析
    一次（带成员上下文）。非群消息或非 mapping 返回空串。
    """
    if not isinstance(raw, Mapping):
        return "", ""
    sender_id = _id_of(raw.get("sender"))
    member = raw.get("member")
    if isinstance(member, Mapping):
        sender_id = _id_of(member) or sender_id
    receiver_raw = raw.get("receiver")
    receiver_id = _id_of(receiver_raw)
    receiver_name = unwrap_string(raw.get("receiver_name")) or _name_of(
        receiver_raw
    )
    return _resolve_room(raw, sender_id, receiver_id, receiver_name)


def parse_inbound(
    raw: Mapping[str, Any],
    *,
    members: Mapping[str, Any] | None = None,
    member_catalog: Mapping[str, Any] | None = None,
) -> GolemInbound | None:
    """把 Golem 的原始消息 dict 归一化成 GolemInbound。

    ``members`` 是 ``username -> 显示名``（或 ``{nickname, display_name}``）
    的群成员表，用于把非 wxid 形态的正文前缀（zhangsan、example_user 等）解析
    成 sender。没有成员表或没命中时保持旧行为：前缀只当显示名，
    sender_id 留空。

    ``member_catalog`` 是 ``username -> GolemMember``（或含 ``display_name`` /
    ``nickname`` 字段的映射）的成员目录。群聊已知发送者 ID 时，群名片
    （``display_name``）优先于 Core 给的原始昵称；没有群名片或目录未就绪时
    保持原来的名字。私聊不受成员目录影响。

    最终显示名如果为空、等于 ``sender_id`` 或形如 ``wxid_...``，统一替换成
    ``SENDER_PLACEHOLDER`` 占位名；``sender_id`` 本身保持原样不动。
    """
    if not isinstance(raw, Mapping):
        return None

    content = unwrap_string(raw.get("content")) or unwrap_string(
        raw.get("push_content")
    )

    sender_raw = raw.get("sender")
    sender_id = _id_of(sender_raw)
    sender_name = unwrap_string(raw.get("sender_name")) or _name_of(sender_raw)
    member = raw.get("member")
    if isinstance(member, Mapping):
        sender_name = _name_of(member) or sender_name
        sender_id = _id_of(member) or sender_id

    receiver_raw = raw.get("receiver")
    receiver_id = _id_of(receiver_raw)
    receiver_name = unwrap_string(raw.get("receiver_name")) or _name_of(
        receiver_raw
    )

    room_id, room_name = _resolve_room(raw, sender_id, receiver_id, receiver_name)

    if room_id and sender_id == room_id:
        # Core 1.0.2 的群消息把 sender 填成群、receiver 填成机器人，
        # 真正的作者只出现在正文前缀里。
        sender_id = ""
        if sender_name == room_id:
            sender_name = ""

    if room_id and not sender_id:
        sender_id = unwrap_string(raw.get("from"))

    prefix_rest, prefix_candidate, prefix_matched = split_sender_prefix(content)
    prefix_group_style = _prefix_is_group_style(content)

    if room_id and prefix_matched:
        candidate = prefix_candidate
        member_info = members.get(candidate) if members else None
        if candidate == room_id:
            content = prefix_rest
        elif sender_id and candidate == sender_id:
            content = prefix_rest
            if member_info is not None and not sender_name:
                sender_name = _member_name(member_info)
        elif candidate.lower().startswith("wxid_"):
            content = prefix_rest
            if not sender_id:
                sender_id = candidate
            if member_info is not None and not sender_name:
                sender_name = _member_name(member_info)
        elif member_info is not None:
            # 非 wxid 的成员 username 只有和成员列表精确匹配时才当身份；
            # 不能把任意 "xxx:" 前缀都当发送人。
            content = prefix_rest
            if not sender_id:
                sender_id = candidate
            if not sender_name:
                sender_name = _member_name(member_info) or candidate
        elif looks_like_bridge_account(candidate):
            # 桥接账号只能当显示名，不能当身份（避免误授权）。
            content = prefix_rest
            if not sender_name:
                sender_name = candidate
        elif prefix_group_style and _looks_like_alias(candidate):
            # 成员列表不可用时的兜底：WeChat 群正文固定用 "别名:\n" 开头，
            # 只保留显示名，sender_id 仍留空；不要吃掉 "注意: 你好"。
            content = prefix_rest
            if not sender_name:
                sender_name = candidate

    if room_id and sender_id and member_catalog:
        display_name, nickname = _catalog_names(member_catalog.get(sender_id))
        if display_name:
            # 群聊显示名优先群名片：Core 的 sender_name 只是原始昵称。
            sender_name = display_name
        elif not sender_name and nickname:
            sender_name = nickname

    # 统一名字出口：空名、等于 sender_id、或 wxid 形态一律用占位名，
    # 避免缓存未命中时把 wxid 当成显示名；sender_id 保持原样不动。
    sender_name = _safe_sender_name(sender_name, sender_id)

    new_id = unwrap_string(raw.get("new_id")) or unwrap_string(raw.get("newId"))
    core_id = unwrap_string(raw.get("id"))
    message_id = new_id or core_id or _fallback_message_id(raw)

    return GolemInbound(
        message_type=message_type_of(raw.get("type")),
        content=content,
        sender_id=sender_id,
        sender_name=sender_name,
        receiver_id=receiver_id,
        receiver_name=receiver_name,
        room_id=room_id,
        room_name=room_name,
        timestamp=_timestamp_of(raw.get("create_time")),
        message_id=message_id,
        new_id=new_id,
        core_id=core_id,
        raw=dict(raw),
    )


def build_astrbot_message(
    inbound: GolemInbound,
    *,
    self_id: str,
    group_name: str | None = None,
) -> AstrBotMessage | None:
    """把 Golem 入站消息转换成 AstrBotMessage。

    非文本类型、或正文为空的消息返回 None（P0 不处理媒体，也不产生空事件）。
    """
    if inbound.message_type not in (None, TEXT_MESSAGE_TYPE):
        return None
    text = inbound.content
    if not text.strip():
        return None

    abm = AstrBotMessage()
    abm.self_id = self_id
    abm.message_id = inbound.message_id
    abm.message_str = text
    abm.message = [Plain(text)]
    abm.raw_message = inbound.raw
    abm.timestamp = inbound.timestamp or int(time.time())

    if inbound.is_group:
        abm.type = MessageType.GROUP_MESSAGE
        name = inbound.room_name or group_name or None
        abm.group = Group(group_id=inbound.room_id, group_name=name)
        abm.session_id = inbound.room_id
        # 非 wxid 前缀没命中成员列表时 sender_id 允许为空，但显示名要保留。
        sender_id = inbound.sender_id
    else:
        abm.type = MessageType.FRIEND_MESSAGE
        abm.group = None
        sender_id = inbound.sender_id or inbound.receiver_id
        abm.session_id = sender_id

    nickname = inbound.sender_name
    if not nickname or _is_wxid_like(nickname) or (
        sender_id and nickname == sender_id
    ):
        nickname = _safe_sender_name(nickname, sender_id)
    abm.sender = MessageMember(
        user_id=sender_id,
        nickname=nickname or None,
    )
    return abm


@dataclass
class GolemOutbound:
    """由 AstrBot 消息链提取出的文本出站内容。

    已废弃（历史兼容）：适配器出站改走 ``golem_outbound_media.plan_outbound``，
    这里仅保留给旧调用方/单测，新代码不要再使用。
    """

    text: str
    mentions: list[str] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)


def split_outbound(chain: Sequence[Any]) -> GolemOutbound:
    """把消息链拆成文本 + @成员 ID 列表。

    已废弃（历史兼容）：生产出站不再使用，见 ``golem_outbound_media``。

    Core 的 remind 只负责协议层的提醒，微信正文里还必须出现 "@群昵称"，
    否则对方看不到 @。At 组件带 name 时直接拼进正文；没有 name 时只保留
    remind（宁可少拼，也不要拼错名字）。
    """
    parts: list[str] = []
    mentions: list[str] = []
    unsupported: list[str] = []

    for component in chain:
        if isinstance(component, Plain):
            parts.append(component.text)
            continue
        if isinstance(component, At):
            target = str(component.qq)
            if target == "all":
                unsupported.append(type(component).__name__ + ":all")
                continue
            if target and target not in mentions:
                mentions.append(target)
            name = (component.name or "").strip()
            if name:
                parts.append(f"@{name} ")
            continue
        unsupported.append(type(component).__name__)

    return GolemOutbound(
        text="".join(parts),
        mentions=mentions,
        unsupported=unsupported,
    )


def build_text_payload(
    receiver: str,
    text: str,
    mentions: Sequence[str] | None = None,
) -> dict[str, Any]:
    """构造 POST /api/message/text 的请求体（已废弃，仅历史兼容/单测）。"""
    return {
        "content": text,
        "receiver": receiver,
        "remind": ",".join(mentions or []),
    }
