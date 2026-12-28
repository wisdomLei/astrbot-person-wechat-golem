"""群聊成员目录提示词与 AI @ 标记处理。

AstrBot 的 LLM 普通回复只产出纯文本，不会自动产生 ``At`` 组件；而 Golem 的
出站 @ 需要 ``At(qq=成员 username, name=显示名)`` 才能同时带协议层
``remind`` 和正文里的 ``@显示名``。这里做两件事：

1. ``inject_member_directory``：在群聊 LLM 请求的 system prompt 末尾按需附加
   当前群可 @ 的成员名单（有界条数/长度；重名成员追加可区分后缀后仍列出），
   并约定模型用 ``[@名字]`` 标记 @。
2. ``rewrite_chain_mentions``：在发送前把 ``[@名字]`` 替换成真实的
   ``Plain + At + Plain``；精确匹配目录标签（含重名后缀）、群名片或昵称，
   同名歧义/未知名字原样保留纯文本，绝不误 @。顺带给只有 ``qq`` 没有 ``name``
   的 ``At`` 补上目录里的显示名（例如模型误用了 AstrBot 的 ``mention_user``）。

本模块只做纯数据/字符串转换，不发起网络请求，方便单测。
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from astrbot.api.message_components import At, Plain

PROMPT_BLOCK_START = "<wechat_group_member_directory>"
PROMPT_BLOCK_END = "</wechat_group_member_directory>"

MAX_PROMPT_MEMBERS = 80
MAX_PROMPT_CHARS = 1500
MAX_MARKER_NAME_LEN = 64

MARKER_TEMPLATE = "[@{name}]"
_PROMPT_HEADER = (
    f"{PROMPT_BLOCK_START}\n"
    "当前是微信群聊。下面是可以 @ 的成员名单（群名片或昵称，每行一位）：\n"
)
_PROMPT_FOOTER = (
    "想 @ 名单里的某位成员时，请在回复正文里原样写 [@名字]（名字必须和名单完全一致），"
    "系统会把它转换成真正的 @ 并提醒对方。\n"
    "重名成员已带（尾号xxxx）后缀，请照抄名单里的完整名字；名单外的名字和 @所有人"
    " 不要使用 @ 标记，也不要输出名单以外的 @ 格式。\n"
    f"{PROMPT_BLOCK_END}"
)


@dataclass(frozen=True)
class MentionTarget:
    """可被 @ 的群成员。"""

    username: str
    name: str


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    return str(value).strip()


def _member_fields(info: Any) -> tuple[str, str, str]:
    """从 GolemMember / mapping 提取 (username, nickname, display_name)。"""
    if info is None:
        return "", "", ""
    if isinstance(info, Mapping):
        return (
            _text(info.get("username")),
            _text(info.get("nickname")),
            _text(info.get("display_name")),
        )
    return (
        _text(getattr(info, "username", "")),
        _text(getattr(info, "nickname", "")),
        _text(getattr(info, "display_name", "")),
    )


def _mention_name(info: Any) -> str:
    _, nickname, display_name = _member_fields(info)
    return display_name or nickname


DUP_SUFFIX_FORMAT = "（尾号{tag}）"
"""重名成员在目录里追加的可区分后缀（取 username 尾部数字）。"""

SEQ_SUFFIX_FORMAT = "（{n}）"
"""username 没有可用尾号时退回的序号后缀。"""


def _username_tag(username: str) -> str:
    """取 username 末尾连续数字（最多 4 位）作为重名成员的稳定区分后缀。

    wxid 常见形态是字母+数字（如 ``wxid_abc123``），尾部数字最稳定、可读；
    纯字母 username 没有数字时返回空串，由调用方退回序号后缀。
    """
    match = re.search(r"(\d{1,6})$", username or "")
    if not match:
        return ""
    return match.group(1)[-4:]


def unique_mention_labels(catalog: Mapping[str, Any] | None) -> dict[str, str]:
    """给目录里每个成员分配一个唯一、可 @ 的显示名。

    基础名优先群名片、其次昵称。仅当基础名在目录里撞名（重名成员）时追加
    ``（尾号xxxx）`` 后缀（username 尾号不可用时退回序号），保证每个成员都
    能得到可唯一解析的 @ 名；不再把重名成员整批排除。返回 ``username -> 标签``，
    username（sender id）始终保留，用于把 @ 精确映射回成员。
    """
    entries: list[tuple[str, str]] = []
    for username_key, info in (catalog or {}).items():
        username = _text(username_key)
        base = _mention_name(info)
        if username and base:
            entries.append((username, base))

    counts: dict[str, int] = {}
    for _, base in entries:
        counts[base] = counts.get(base, 0) + 1

    used: set[str] = set()
    seq: dict[str, int] = {}
    labels: dict[str, str] = {}
    for username, base in entries:
        if counts.get(base, 0) <= 1:
            label = base
        else:
            tag = _username_tag(username)
            if tag:
                label = f"{base}{DUP_SUFFIX_FORMAT.format(tag=tag)}"
            else:
                n = seq.get(base, 0) + 1
                seq[base] = n
                label = f"{base}{SEQ_SUFFIX_FORMAT.format(n=n)}"
        if len(label) > MAX_MARKER_NAME_LEN:
            label = label[:MAX_MARKER_NAME_LEN]
        candidate = label
        extra = 1
        # 极端情况下不同基础名拼出的标签可能再次撞名，继续加序号直到唯一。
        while candidate in used:
            extra += 1
            candidate = f"{label}·{extra}"
            if len(candidate) > MAX_MARKER_NAME_LEN:
                candidate = candidate[:MAX_MARKER_NAME_LEN]
        used.add(candidate)
        labels[username] = candidate
    return labels


def resolve_mention_target(
    name: str,
    catalog: Mapping[str, Any] | None,
) -> MentionTarget | None:
    """按目录标签（含重名后缀）、群名片或昵称精确匹配唯一成员。

    先按 ``unique_mention_labels`` 生成的唯一标签匹配（重名成员用带后缀的
    标签即可精确 @）；再退回旧的群名片/昵称精确匹配。任何方式命中多个成员
    （真歧义）都返回 ``None``，保持纯文本，绝不误 @。
    """
    candidate = _text(name)
    if not candidate or not catalog or len(candidate) > MAX_MARKER_NAME_LEN:
        return None

    label_matches: list[str] = []
    for username_key, label in unique_mention_labels(catalog).items():
        if label != candidate:
            continue
        info = catalog.get(username_key)
        display = _mention_name(info) or candidate
        if not display:
            continue
        label_matches.append(username_key)
    if len(label_matches) == 1:
        username = label_matches[0]
        info = catalog.get(username)
        return MentionTarget(
            username=username,
            name=_mention_name(info) or candidate,
        )
    if len(label_matches) > 1:
        return None

    matches: dict[str, MentionTarget] = {}
    for username_key, info in catalog.items():
        username = _text(username_key)
        _, nickname, display_name = _member_fields(info)
        if not username:
            continue
        if candidate != display_name and candidate != nickname:
            continue
        display = display_name or nickname
        if not display:
            continue
        matches[username] = MentionTarget(username=username, name=display)

    if len(matches) != 1:
        return None
    return next(iter(matches.values()))


def _advertisable_names(catalog: Mapping[str, Any]) -> list[str]:
    """提示词里可列出的唯一 @ 名（重名成员带后缀，仍可精确解析）。"""
    return list(unique_mention_labels(catalog).values())


def build_member_directory_prompt(
    catalog: Mapping[str, Any] | None,
    *,
    max_members: int = MAX_PROMPT_MEMBERS,
    max_chars: int = MAX_PROMPT_CHARS,
) -> str:
    """构造注入 system prompt 的成员目录块；没有可用名字时返回空串。"""
    if not catalog or max_members <= 0 or max_chars <= 0:
        return ""
    names = _advertisable_names(catalog)
    if not names:
        return ""

    fixed_len = len(_PROMPT_HEADER) + len(_PROMPT_FOOTER)
    budget = max_chars - fixed_len
    if budget <= 0:
        return ""

    lines: list[str] = []
    used = 0
    omitted = 0
    for index, name in enumerate(names):
        if len(lines) >= max_members:
            omitted = len(names) - index
            break
        line = f"- {name}\n"
        if used + len(line) > budget:
            omitted = len(names) - index
            break
        lines.append(line)
        used += len(line)
    if not lines:
        return ""
    if omitted:
        note = f"…（另有 {omitted} 位成员未列出）\n"
        if used + len(note) <= budget:
            lines.append(note)

    block = _PROMPT_HEADER + "".join(lines) + _PROMPT_FOOTER
    if len(block) > max_chars:
        return ""
    return block


def inject_member_directory(
    req: Any,
    catalog: Mapping[str, Any] | None,
    *,
    max_members: int = MAX_PROMPT_MEMBERS,
    max_chars: int = MAX_PROMPT_CHARS,
) -> bool:
    """幂等把成员目录追加到 ``req.system_prompt``。"""
    block = build_member_directory_prompt(
        catalog,
        max_members=max_members,
        max_chars=max_chars,
    )
    if not block:
        return False
    prompt = str(getattr(req, "system_prompt", "") or "")
    if PROMPT_BLOCK_START in prompt:
        return False
    if prompt.strip():
        req.system_prompt = f"{prompt.rstrip()}\n\n{block}"
    else:
        req.system_prompt = block
    return True


def _is_at_all(component: At) -> bool:
    return str(getattr(component, "qq", "")).strip() == "all"


def _at_with_name(component: At, catalog: Mapping[str, Any]) -> tuple[At, bool]:
    """给只有 qq 没有 name 的 At 补上目录显示名；拿不到就原样保留。"""
    if _is_at_all(component):
        return component, False
    if str(getattr(component, "name", "") or "").strip():
        return component, False
    target_id = _text(getattr(component, "qq", ""))
    if not target_id or not catalog:
        return component, False
    info = catalog.get(target_id)
    name = _mention_name(info) if info is not None else ""
    if not name:
        return component, False
    return At(qq=component.qq, name=name), True


def _rewrite_plain(
    component: Plain,
    catalog: Mapping[str, Any],
    marker_pattern: Any,
) -> tuple[list[Any], bool]:
    text = component.text or ""
    if "[@" not in text:
        return [component], False

    parts: list[Any] = []
    position = 0
    changed = False
    for match in marker_pattern.finditer(text):
        target = resolve_mention_target(match.group(1), catalog)
        if target is None:
            # 名单外/重名：原样保留文本，不误 @。
            continue
        if match.start() > position:
            before = text[position : match.start()]
            if before:
                parts.append(Plain(before))
        parts.append(At(qq=target.username, name=target.name))
        position = match.end()
        changed = True

    if not changed:
        return [component], False
    if position < len(text):
        tail = text[position:]
        if tail:
            parts.append(Plain(tail))
    return parts, True


def rewrite_chain_mentions(
    chain: Sequence[Any],
    catalog: Mapping[str, Any] | None,
) -> tuple[list[Any], bool]:
    """把消息链里的 ``[@名字]`` 替换成真实 At，并补全无 name 的 At。

    返回 ``(新链, 是否有改动)``。目录为空时仍会保留原组件（不会报错）。
    """
    marker_pattern = re.compile(
        rf"\[@([^\[\]\r\n]{{1,{MAX_MARKER_NAME_LEN}}})\]"
    )
    resolved_catalog = catalog or {}
    new_chain: list[Any] = []
    changed = False
    for component in chain:
        if isinstance(component, Plain):
            parts, plain_changed = _rewrite_plain(
                component,
                resolved_catalog,
                marker_pattern,
            )
            new_chain.extend(parts)
            changed = changed or plain_changed
        elif isinstance(component, At):
            updated, at_changed = _at_with_name(component, resolved_catalog)
            new_chain.append(updated)
            changed = changed or at_changed
        else:
            new_chain.append(component)
    return new_chain, changed


__all__ = [
    "MARKER_TEMPLATE",
    "MAX_MARKER_NAME_LEN",
    "MAX_PROMPT_CHARS",
    "MAX_PROMPT_MEMBERS",
    "MentionTarget",
    "PROMPT_BLOCK_END",
    "PROMPT_BLOCK_START",
    "build_member_directory_prompt",
    "inject_member_directory",
    "resolve_mention_target",
    "rewrite_chain_mentions",
    "unique_mention_labels",
]
