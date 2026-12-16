"""引用合并转发的 LLM 请求兜底注入。

AstrBot 主 Agent 通常会从消息链的 ``Reply`` 提取引用文本，写入
``req.extra_user_content_parts`` 的 ``<Quoted Message>`` 文本块。但微信引用
合并转发时，事件正文可能只剩 ``@机器人``，而引用副本（``recorditem`` 为空）
在适配器已回查出转发正文后，仍可能因运行路径/旧版宿主没有把 ``Reply``
带进模型请求。这里在 ``on_llm_request`` 做一层幂等兜底：

* 只在事件明确带有「引用合并转发」信息时生效；
* 若请求里已经有 ``<Quoted Message>`` 或已包含同一段转发正文，则不重复注入；
* 兜底时把转发正文（含 ``[图片]`` 占位）追加到 ``req.prompt``，让模型与
  请求日志都能看到；普通文本/图片引用不受影响。
"""

from __future__ import annotations

import re
from typing import Any

from astrbot.api.message_components import Plain, Reply

QUOTED_BLOCK_START = "<Quoted Message>"
QUOTED_BLOCK_END = "</Quoted Message>"


def _compact(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "")).strip()


def _reply_text(reply: Reply) -> str:
    message_str = getattr(reply, "message_str", "") or ""
    if str(message_str).strip():
        return str(message_str).strip()
    chain = getattr(reply, "chain", None) or []
    parts: list[str] = []
    for component in chain:
        if isinstance(component, Plain) and component.text:
            parts.append(component.text)
    return "".join(parts).strip()


def _looks_like_forward_text(text: str) -> bool:
    stripped = (text or "").lstrip()
    return stripped == "[聊天记录]" or stripped.startswith("[聊天记录] ")


def extract_quoted_forward(event: Any) -> tuple[str, str] | None:
    """从事件提取被引用的合并转发 (sender_name, text)；不是转发引用返回 None。"""
    message_obj = getattr(event, "message_obj", None)
    if message_obj is None:
        return None

    replies = [
        component
        for component in (getattr(message_obj, "message", None) or [])
        if isinstance(component, Reply)
    ]
    reply = replies[0] if replies else None

    explicit = bool(getattr(message_obj, "quoted_forward", False))
    text = str(getattr(message_obj, "quoted_forward_text", "") or "").strip()
    if not text and reply is not None:
        text = _reply_text(reply)
    if not text:
        # 兼容只带 quoted_text/ref_msg 标记的事件（或旧构建未保留 Reply）。
        text = str(getattr(message_obj, "quoted_text", "") or "").strip()
        ref_msg = getattr(message_obj, "ref_msg", None)
        if not text and isinstance(ref_msg, dict):
            text = str(ref_msg.get("text") or "").strip()
    if not text:
        return None
    if not explicit and not _looks_like_forward_text(text):
        return None

    sender = str(
        getattr(message_obj, "quoted_forward_sender_name", "") or ""
    ).strip()
    if not sender and reply is not None:
        sender = str(getattr(reply, "sender_nickname", "") or "").strip()
    return sender, text


def _part_text(part: Any) -> str:
    if isinstance(part, dict):
        text = part.get("text")
        return str(text or "")
    return str(getattr(part, "text", "") or "")


def _already_injected(req: Any, quote_text: str) -> bool:
    compact_quote = _compact(quote_text)
    for part in getattr(req, "extra_user_content_parts", None) or []:
        text = _part_text(part)
        if QUOTED_BLOCK_START in text:
            if not compact_quote or compact_quote in _compact(text):
                return True
            # 已有宿主生成的引用块（可能来自同一个 Reply），不重复追加。
            return True
    prompt = str(getattr(req, "prompt", "") or "")
    if QUOTED_BLOCK_START in prompt:
        return True
    if compact_quote and compact_quote in _compact(prompt):
        return True
    return False


def inject_quoted_forward_into_request(event: Any, req: Any) -> bool:
    """必要时把引用合并转发的正文与图片占位注入当前 LLM 请求。"""
    found = extract_quoted_forward(event)
    if found is None:
        return False
    sender, quote_text = found
    if not quote_text or _already_injected(req, quote_text):
        return False

    prefix = f"({sender}): " if sender else ""
    block = f"{QUOTED_BLOCK_START}\n{prefix}{quote_text}\n{QUOTED_BLOCK_END}"
    prompt = str(getattr(req, "prompt", "") or "")
    if prompt.strip():
        req.prompt = f"{prompt.rstrip()}\n\n{block}"
    else:
        req.prompt = block
    return True
