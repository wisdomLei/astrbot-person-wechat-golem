"""Golem 入站富媒体与引用解析。

职责分三层：

* ``parse_rich_inbound``：纯解析。把 type=3/34/43/47/49 的 XML 归一化
  成 ``MediaSpec`` / ``QuoteInfo`` / @ 成员，不做任何网络请求，方便单测。
  合并转发（appmsg type=19）的图片条目也在这里解析成 ``MediaSpec``。
* ``InboundMediaService``：下载与落盘。所有失败都抛异常，由上层降级成
  占位文本，绝不让一条消息因为附件而消失。
* ``build_rich_message``：把解析结果和下载结果组装成 AstrBotMessage；
  转发记录的图片附在正文之后，并把文本+图片元数据写进本地小索引。

报文里的 XML 来自不可信输入：解析时删除非法控制字符，属性提取只接受
明确的名字，外部 URL 只允许公网 http(s)，且下载时不携带 Core 的 token。

磁盘占用按“总量 + 保留时长”双阈值清理：每次落盘后检查一次，超过总大小
或超过 TTL 的文件按 mtime 从旧到新删除；只扫描插件自己的 inbound 目录。
"""

from __future__ import annotations

import asyncio
import html
import io
import ipaddress
import re
import threading
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from astrbot import logger

try:  # Pillow 随 AstrBot 安装；缺失时退回文件头魔数校验
    from PIL import Image as PILImage
    from PIL import ImageFile as PILImageFile
    from PIL import ImageOps as PILImageOps
except Exception:  # pragma: no cover - 仅在缺 Pillow 的环境触发
    PILImage = None  # type: ignore[assignment]
    PILImageFile = None  # type: ignore[assignment]
    PILImageOps = None  # type: ignore[assignment]
from astrbot.api.message_components import At, File, Image, Plain, Record, Reply, Video
from astrbot.api.platform import AstrBotMessage
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

from .golem_forward_images import (
    FORWARD_EXPIRED_NOTICE,
    FORWARD_UNAVAILABLE_NOTICE,
    ForwardImageIndex,
    ForwardIndexEntry,
)
from .golem_mapper import (
    TEXT_MESSAGE_TYPE,
    GolemInbound,
    build_astrbot_message,
    unwrap_string,
)

IMAGE_MESSAGE_TYPE = 3
VOICE_MESSAGE_TYPE = 34
VIDEO_MESSAGE_TYPE = 43
EMOJI_MESSAGE_TYPE = 47
APP_MESSAGE_TYPE = 49

MEDIA_MESSAGE_TYPES = frozenset(
    {
        IMAGE_MESSAGE_TYPE,
        VOICE_MESSAGE_TYPE,
        VIDEO_MESSAGE_TYPE,
        EMOJI_MESSAGE_TYPE,
        APP_MESSAGE_TYPE,
    }
)

PLACEHOLDERS = {
    IMAGE_MESSAGE_TYPE: "[图片]",
    VOICE_MESSAGE_TYPE: "[语音]",
    VIDEO_MESSAGE_TYPE: "[视频]",
    EMOJI_MESSAGE_TYPE: "[表情]",
    APP_MESSAGE_TYPE: "[应用消息]",
}

MAX_IMAGE_BYTES = 20 * 1024 * 1024
MAX_VOICE_BYTES = 20 * 1024 * 1024
MAX_EMOJI_BYTES = 20 * 1024 * 1024
MAX_VIDEO_BYTES = 200 * 1024 * 1024
MAX_FILE_BYTES = 100 * 1024 * 1024

DEFAULT_CACHE_MAX_BYTES = 200 * 1024 * 1024
DEFAULT_CACHE_TTL_S = 24 * 3600
PRUNE_INTERVAL_S = 60.0

FORWARD_RECORD_TYPE = 19
"""合并转发聊天记录的 appmsg 子类型。"""

DEFAULT_FORWARD_RECORD_MAX_ITEMS = 50
FORWARD_RECORD_MAX_ITEMS_HARD_LIMIT = 500
FORWARD_RECORD_MAX_ITEM_CHARS = 500
FORWARD_RECORD_MAX_TOTAL_CHARS = 6000

DEFAULT_FORWARD_RECORD_MAX_IMAGES = 6
"""一条合并转发记录默认最多下载几张图片。"""

FORWARD_RECORD_MAX_IMAGES_HARD_LIMIT = 20
"""``forward_record_max_images`` 的硬上限，避免一条消息打爆模型请求。"""

MAX_FORWARD_IMAGE_BYTES = 10 * 1024 * 1024
"""转发记录里单张图片的体积上限；超过时保留 ``[图片]`` 占位。"""

_FORWARD_ITEM_PLACEHOLDERS = {
    2: PLACEHOLDERS[IMAGE_MESSAGE_TYPE],
    3: PLACEHOLDERS[VOICE_MESSAGE_TYPE],
    4: PLACEHOLDERS[VIDEO_MESSAGE_TYPE],
    5: "[链接]",
    6: "[文件]",
    17: "[位置]",
}
_FORWARD_XML_MARKER = re.compile(
    r"<\s*(?:msg|appmsg|recordinfo|recorditem|datalist|dataitem|img|voicemsg|videomsg)\b",
    re.I,
)

_SENDER_PREFIX = re.compile(r"^[^\n:]{1,128}:\s*\r?\n")
_REFERMSG_BLOCK = re.compile(r"(?is)<refermsg\b[^>]*>(.*?)</refermsg>")
_INVALID_XML_CHARS = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f]")
_CDATA = re.compile(r"^<!\[CDATA\[(.*)\]\]>$", re.S)
_IMG_EXTENSIONS = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
}
_VOICE_ENCODINGS = {
    0: (".amr", "audio/amr"),
    1: (".speex", "audio/speex"),
    4: (".silk", "audio/silk"),
}


def placeholder_for_type(message_type: int | None) -> str:
    return PLACEHOLDERS.get(int(message_type or 0), "[暂不支持的消息类型]")


# ------------------------------------------------------------------ XML 工具


def _local_name(tag: Any) -> str:
    text = str(tag)
    if "}" in text:
        text = text.split("}", 1)[1]
    return text.lower()


def _strip_sender_prefix(text: str) -> str:
    """剥掉 Core 可能仍留在正文前的 ``昵称:\\n``（仅当后面是 XML）。"""
    trimmed = text.lstrip()
    match = _SENDER_PREFIX.match(trimmed)
    if match and trimmed[match.end() :].lstrip().startswith("<"):
        return trimmed[match.end() :]
    return trimmed


def normalize_xml(content: Any) -> str:
    """归一化内嵌 XML：去发送者前缀、解一层或多层 HTML 转义。"""
    text = _strip_sender_prefix(unwrap_string(content))
    if not text:
        return ""
    for _ in range(3):
        if not text.lstrip().lower().startswith("&lt;"):
            break
        decoded = html.unescape(text).strip()
        if not decoded or decoded == text:
            break
        text = _strip_sender_prefix(decoded)
    return text


def parse_xml(content: Any) -> ET.Element | None:
    text = _INVALID_XML_CHARS.sub("", normalize_xml(content))
    start = text.find("<")
    if start < 0:
        return None
    text = text[start:]
    try:
        return ET.fromstring(text)
    except ET.ParseError:
        return None


def find_element(root: ET.Element | None, tag: str) -> ET.Element | None:
    if root is None:
        return None
    wanted = tag.lower()
    for node in root.iter():
        if _local_name(node.tag) == wanted:
            return node
    return None


def _direct_child(element: ET.Element | None, tag: str) -> ET.Element | None:
    if element is None:
        return None
    wanted = tag.lower()
    for child in list(element):
        if _local_name(child.tag) == wanted:
            return child
    return None


def _node_text(element: ET.Element | None) -> str:
    if element is None:
        return ""
    text = "".join(element.itertext()).strip()
    match = _CDATA.match(text)
    if match:
        text = match.group(1).strip()
    return text


def _direct_text(element: ET.Element | None, tag: str) -> str:
    return _node_text(_direct_child(element, tag))


def _non_zero_text(element: ET.Element | None, *tags: str) -> str:
    """按顺序取第一个非空且非 ``"0"`` 的标签文本（微信用 ``"0"`` 占位）。"""
    for tag in tags:
        value = _direct_text(element, tag)
        if value and value != "0":
            return value
    return ""


def _is_room_id(value: str) -> bool:
    return value.strip().lower().endswith("@chatroom")


def _quote_sender(refer: ET.Element | None) -> str:
    """被引用消息的发送者；群里 ``fromusr`` 可能是 ``xxx@chatroom`` 群号，跳过。"""
    for tag in ("chatusr", "chatuser", "fromusr", "fromuser"):
        value = _direct_text(refer, tag)
        if value and not _is_room_id(value):
            return value
    return ""


def _node_inner_xml(element: ET.Element | None) -> str:
    """取元素的文本或子节点序列化结果（引用内容可能是转义 XML）。"""
    if element is None:
        return ""
    if len(element) == 0:
        return _node_text(element)
    parts = [element.text or ""]
    for child in list(element):
        try:
            parts.append(ET.tostring(child, encoding="unicode"))
        except (TypeError, ValueError):
            parts.append("".join(child.itertext()))
    return "".join(parts).strip()


def embedded_text(content: Any, tag: str) -> str:
    """容错提取 ``<tag>文本</tag>``；XML 非法时仍能保住标题和链接。"""
    text = normalize_xml(content)
    pattern = re.compile(
        r"(?is)<" + re.escape(tag) + r"(?:\s[^>]*)?>(.*?)</" + re.escape(tag) + r">"
    )
    match = pattern.search(text)
    if not match:
        return ""
    value = match.group(1).strip()
    cdata = _CDATA.match(value)
    if cdata:
        value = cdata.group(1).strip()
    return html.unescape(re.sub(r"<[^>]+>", "", value)).strip()


_REFERMSG_SCALAR_TAGS = (
    "type",
    "svrid",
    "newid",
    "new_id",
    "fromusr",
    "fromuser",
    "chatusr",
    "chatuser",
    "displayname",
    "createtime",
)


def _raw_tag_inner(fragment: str, tag: str) -> str:
    """不解析 XML，按标签名截取内层原文（用于容错恢复 refermsg）。"""
    match = re.search(
        r"(?is)<" + re.escape(tag) + r"\b[^>]*>(.*?)</" + re.escape(tag) + r">",
        fragment,
    )
    if not match:
        return ""
    value = match.group(1).strip()
    cdata = _CDATA.match(value)
    if cdata:
        value = cdata.group(1).strip()
    return value


def _refermsg_from_fragment(fragment: str) -> ET.Element | None:
    """XML 不合法时从 ``<refermsg>`` 片段恢复字段与 content 原文。"""
    if not fragment.strip():
        return None
    refer = ET.Element("refermsg")
    found = False
    for tag in _REFERMSG_SCALAR_TAGS:
        raw = _raw_tag_inner(fragment, tag)
        if not raw:
            continue
        value = html.unescape(re.sub(r"<[^>]+>", "", raw)).strip()
        child = ET.SubElement(refer, tag)
        child.text = value
        found = True
    content = _raw_tag_inner(fragment, "content")
    if content:
        child = ET.SubElement(refer, "content")
        child.text = content
        found = True
    return refer if found else None


def _fallback_refermsg(content: Any) -> ET.Element | None:
    """外围 appmsg XML 解析失败时，仍从原文中恢复 ``<refermsg>``。"""
    text = normalize_xml(content)
    if not text:
        return None
    match = _REFERMSG_BLOCK.search(text)
    if not match:
        return None
    fragment = match.group(1).strip()
    candidate = _INVALID_XML_CHARS.sub(
        "",
        f"<refermsg>{fragment}</refermsg>",
    )
    try:
        parsed = ET.fromstring(candidate)
    except ET.ParseError:
        parsed = None
    if parsed is not None and _local_name(parsed.tag) == "refermsg":
        return parsed
    return _refermsg_from_fragment(fragment)


def attribute_text(content: Any, name: str) -> str:
    """容错属性提取：XML 解析失败时仍能从片段里拿到 CDN 字段。"""
    text = normalize_xml(content)
    pattern = re.compile(
        r"(?i)(?<![\w:-])" + re.escape(name) + r"\s*=\s*"
        r'(?:"([^"]*)"|\'([^\']*)\'|([^\s>]+))'
    )
    match = pattern.search(text)
    if not match:
        return ""
    value = next((group for group in match.groups() if group is not None), "")
    return html.unescape(value).strip()


def _attr(element: ET.Element | None, content: Any, name: str) -> str:
    if element is not None:
        for key, value in element.attrib.items():
            if _local_name(key) == name.lower():
                return html.unescape(str(value)).strip()
    return attribute_text(content, name)


def _to_int(value: Any) -> int:
    """转 int；优先按十进制整数解析，避免 17 位消息 ID 被 float 截断。"""
    text = unwrap_string(value).strip()
    try:
        return int(text)
    except (TypeError, ValueError):
        pass
    try:
        return int(float(text))
    except (TypeError, ValueError):
        return 0


def _prefixed(label: str, text: str) -> str:
    text = (text or "").strip()
    return f"{label} {text}" if text else label


def _is_placeholder_url(url: str) -> bool:
    """客户端版本过旧时微信会塞一个“请升级”的占位链接，不展示。"""
    lower = (url or "").lower()
    return "support.weixin.qq.com/update" in lower


def _with_url(text: str, url: str) -> str:
    text = (text or "").strip()
    url = (url or "").strip()
    if not url or url in text or _is_placeholder_url(url):
        return text
    return f"{text}\n{url}" if text else url


def _is_http_url(value: str) -> bool:
    try:
        parsed = urlparse((value or "").strip())
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _is_public_http_url(value: str) -> bool:
    """只允许公网 http(s)，避免把适配器当成 SSRF 代理。"""
    if not _is_http_url(value):
        return False
    host = urlparse(value).hostname or ""
    if host.lower() in ("localhost", "localhost.localdomain"):
        return False
    if host.lower().endswith((".local", ".internal")):
        return False
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return True
    return address.is_global


def _first_http_url(*values: str) -> str:
    for value in values:
        if _is_http_url(value):
            return value.strip()
    return ""


def _first_cdn_id(*values: str) -> str:
    for value in values:
        value = (value or "").strip()
        if value and not _is_http_url(value):
            return value
    return ""


# --------------------------------------------------------------- 数据结构


@dataclass(frozen=True)
class MediaSpec:
    """一个待下载的附件；下载失败时使用 ``placeholder``。"""

    kind: str
    placeholder: str
    file_id: str = ""
    key: str = ""
    mid_file_id: str = ""
    mid_key: str = ""
    alt_file_id: str = ""
    alt_key: str = ""
    url: str = ""
    thumb_url: str = ""
    size: int = 0
    name: str = ""
    ext: str = ""
    message_id: int = 0
    new_id: int = 0
    sender: str = ""
    alt_sender: str = ""
    """备选发送者：主 ``sender`` 取图失败后再试（例如引用者本人）。"""
    duration_ms: int = 0
    format_code: int = 0
    local_path: str = ""
    """已落盘的本地文件；转发记录引用回查时优先复用，省一次 CDN 下载。"""
    from_record: bool = False
    """来自合并转发记录的条目：没有消息身份，不能回退到当前消息 id 取图。"""


@dataclass(frozen=True)
class QuoteInfo:
    message_id: str
    sender_id: str
    sender_name: str
    text: str
    quoted_type: str = ""
    """``refermsg/type`` 原值（3=图片、34=语音、43=视频、47=表情、49=应用消息…）。"""
    media_kind: str = ""
    """被引用内容的媒体类型：image/voice/video/emoji/file/app；纯文本为 text。"""
    media: tuple[MediaSpec, ...] = ()
    """从 ``refermsg/content`` 里取回的可下载媒体；字段与直接入站完全一致。

    WeChat 4.x 的 ``refermsg/content`` 是一段转义后的完整 XML（内含 ``<img>``），
    所以被引用图片能用和直接发图相同的 url/key/message_id 下载链路取回。
    """
    lookup_message_ids: tuple[str, ...] = ()
    """``refermsg`` 里出现的候选消息 ID（svrid/newid/new_id），用于按原消息 id 反查。"""
    forward_record: bool = False
    """被引用内容是一条合并转发记录（不论副本里有没有条目）。"""
    forward_placeholder: bool = False
    """被引用的是合并转发卡片且正文只有占位标题，需要尝试按 id 回查原文。"""


@dataclass
class ParsedInbound:
    text: str
    media: list[MediaSpec] = field(default_factory=list)
    quote: QuoteInfo | None = None
    mentions: list[tuple[str, str]] = field(default_factory=list)
    record_images: tuple[MediaSpec, ...] = ()
    """合并转发记录里的图片条目（渲染文本仍保留 ``[图片]`` 占位）。"""
    is_forward_record: bool = False
    """本条入站是合并转发卡片（appmsg type=19），供写转发索引判断。"""
    skip: bool = False
    """整条消息都应被丢弃（例如 appmsg type=74 的文件上传通知）。"""


@dataclass(frozen=True)
class ForwardItem:
    """合并转发记录里的一个条目。

    ``nested`` 只解析一层：嵌套记录的子条目最多再带一层，更深的记录
    只保留 ``[聊天记录] 标题`` 头部，避免递归爆炸。
    """

    data_type: int
    text: str
    sender: str
    time: str
    nested: "ForwardRecord | None" = None
    images: tuple[MediaSpec, ...] = ()
    """该条目自带的图片（仅 ``datatype=2`` 且拿到 CDN 字段时有值）。"""


@dataclass(frozen=True)
class ForwardRecord:
    """一条 type=19 的合并转发聊天记录。"""

    title: str
    desc: str
    count: int
    items: tuple[ForwardItem, ...]

    @property
    def has_data(self) -> bool:
        return bool(self.items)

    def images(self) -> tuple[MediaSpec, ...]:
        """按渲染顺序收集图片条目：父条目在前，一层嵌套的子条目随后。"""
        result: list[MediaSpec] = []
        seen: set[tuple[str, ...]] = set()

        def walk(record: "ForwardRecord | None") -> None:
            if record is None:
                return
            for item in record.items:
                for spec in item.images:
                    signature = (
                        spec.file_id,
                        spec.key,
                        spec.mid_file_id,
                        spec.mid_key,
                        spec.alt_file_id,
                        spec.alt_key,
                        spec.url,
                        spec.thumb_url,
                    )
                    if signature in seen:
                        continue
                    seen.add(signature)
                    result.append(spec)
                walk(item.nested)

        walk(self)
        return tuple(result[:FORWARD_RECORD_MAX_IMAGES_HARD_LIMIT])


# ------------------------------------------------------------------ 解析


def _forward_max_items(value: Any) -> int:
    """把配置里的条目上限夹在合理区间，坏值回退默认。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = DEFAULT_FORWARD_RECORD_MAX_ITEMS
    return max(1, min(parsed, FORWARD_RECORD_MAX_ITEMS_HARD_LIMIT))


def _own_text(element: ET.Element | None) -> str:
    """只取元素自身的文字，不把子节点（嵌套记录/媒体）的文字摊平。"""
    if element is None:
        return ""
    text = element.text or ""
    text = text.strip()
    match = _CDATA.match(text)
    if match:
        text = match.group(1).strip()
    return text


def _record_plain_text(value: str) -> str:
    """把记录条目的文字清洗成一行可读文本；XML 片段一律丢弃。"""
    text = (value or "").strip()
    if not text:
        return ""
    match = _CDATA.match(text)
    if match:
        text = match.group(1).strip()
    text = html.unescape(text)
    if _FORWARD_XML_MARKER.search(text):
        return ""
    text = re.sub(r"<[^>]+>", "", text)
    text = " ".join(text.split())
    if len(text) > FORWARD_RECORD_MAX_ITEM_CHARS:
        text = text[:FORWARD_RECORD_MAX_ITEM_CHARS].rstrip() + "…"
    return text


def _record_int_attr(element: ET.Element | None, name: str) -> int:
    if element is None:
        return 0
    wanted = name.lower()
    for key, value in element.attrib.items():
        if _local_name(key) == wanted:
            return _to_int(value)
    return 0


def _record_data_type(element: ET.Element) -> int:
    value = _record_int_attr(element, "datatype")
    if value:
        return value
    return _to_int(_direct_text(element, "datatype"))


def _record_item_text(element: ET.Element, data_type: int) -> str:
    text = _record_plain_text(_own_text(_direct_child(element, "datadesc")))
    if data_type == 5 and _is_http_url(text):
        # 链接条目只有 URL、没有标题时不把带追踪参数的长链接交给模型。
        text = ""
    if not text:
        title = _record_plain_text(_own_text(_direct_child(element, "datatitle")))
        if title and not _is_http_url(title):
            text = title
    placeholder = _FORWARD_ITEM_PLACEHOLDERS.get(data_type, "")
    if not text:
        return placeholder
    if placeholder and not text.startswith(placeholder):
        text = f"{placeholder} {text}"
    return text


def _format_record_time(value: str) -> str:
    """把 ``2026-11-23 19:55:31`` / ISO 时间压成 ``19:55``，保留可读性。"""
    text = " ".join((value or "").split())
    if not text:
        return ""
    if "T" in text:
        text = text.split("T", 1)[1]
    elif " " in text:
        text = text.split(" ", 1)[1]
    if re.match(r"^\d{2}:\d{2}", text):
        return text[:5]
    return text[:32]


def _nested_forward_record(
    element: ET.Element,
    *,
    depth: int,
    max_items: int,
) -> "ForwardRecord | None":
    if depth >= 1:
        return None
    for tag in ("recordinfo", "recorditem"):
        child = _direct_child(element, tag)
        if child is not None:
            return _record_from_element(child, depth=depth + 1, max_items=max_items)
    inner = _node_inner_xml(element)
    lower = inner.lower()
    if "<recordinfo" in lower or "<recorditem" in lower:
        return parse_forward_record(inner, depth=depth + 1, max_items=max_items)
    return None


def _record_image_spec(element: ET.Element) -> MediaSpec | None:
    """从 ``dataitem`` 提取图片条目的 CDN 字段。

    线上 4.x 记录里的图片条目只有一对主图和一对缩略图：

    ``cdndataurl``/``cdndatakey`` + ``cdnthumburl``/``cdnthumbkey``/``cdnthumbaeskey``；
    老报文还会出现 ``cdnbigimgurl``/``cdnmidimgurl``/``aeskey``、``<group>``
    里的 ``fileid``/``midfileid``/``thumbfileid``/``key``，或嵌套一个完整的
    ``<img>`` 元素。这里把它们归一到 ``MediaSpec`` 的三个下载槽位
    （主图 / 中图 / 缩略图），下载顺序与直接发图一致。

    拿不到任何可用标识时返回 ``None``，渲染文本里的 ``[图片]`` 占位保留。
    """
    group = _direct_child(element, "group")

    def field(tag: str) -> str:
        value = _direct_text(element, tag)
        if value:
            return value
        return _direct_text(group, tag) if group is not None else ""

    data_url = field("cdndataurl")
    data_key = field("cdndatakey")
    big_url = field("cdnbigimgurl")
    big_key = field("cdnbigimgaeskey")
    mid_url = field("cdnmidimgurl")
    mid_key = field("cdnmidimgaeskey")
    thumb_url = field("cdnthumburl")
    thumb_key = field("cdnthumbkey") or field("cdnthumbaeskey")
    aeskey = field("aeskey")
    group_file = field("fileid")
    group_mid = field("midfileid")
    group_thumb = field("thumbfileid")
    group_key = field("key")

    pairs: list[tuple[str, str]] = []

    def add_pair(raw_id: str, raw_key: str) -> None:
        cdn_id = _first_cdn_id(raw_id)
        key = (raw_key or "").strip()
        if cdn_id and key and (cdn_id, key) not in pairs:
            pairs.append((cdn_id, key))

    add_pair(data_url, data_key or aeskey)
    add_pair(big_url, big_key or aeskey)
    add_pair(mid_url, mid_key or aeskey)
    add_pair(group_file, group_key)
    add_pair(group_mid, group_key)

    thumb_id = _first_cdn_id(thumb_url)
    thumb_pair_key = (thumb_key or "").strip()
    if not thumb_id:
        thumb_id = _first_cdn_id(group_thumb)
        if thumb_id:
            thumb_pair_key = thumb_pair_key or group_key
    if thumb_id and not thumb_pair_key and not pairs:
        # 老报文只有一个 aeskey，主图和缩略图共用。
        thumb_pair_key = aeskey

    url = _first_http_url(data_url, big_url, mid_url)
    thumb_http = _first_http_url(thumb_url)
    size = _to_int(
        field("datasize")
        or field("cdnbigimgsize")
        or field("length")
        or field("filesize")
    )

    embedded = find_element(element, "img")
    if embedded is not None and _local_name(embedded.tag) == "img":
        try:
            embedded_spec = _image_spec(
                ET.tostring(embedded, encoding="unicode"),
                message_id=0,
                new_id=0,
                sender="",
            )
        except (TypeError, ValueError):
            embedded_spec = None
        if embedded_spec is not None:
            url = url or embedded_spec.url
            add_pair(embedded_spec.file_id, embedded_spec.key)
            add_pair(embedded_spec.mid_file_id, embedded_spec.mid_key)
            if not thumb_id and embedded_spec.alt_file_id and embedded_spec.alt_key:
                thumb_id = embedded_spec.alt_file_id
                thumb_pair_key = embedded_spec.alt_key
            if size <= 0:
                size = embedded_spec.size

    if not pairs and not thumb_id and not url and not thumb_http:
        return None

    primary = pairs[0] if pairs else ("", "")
    secondary = pairs[1] if len(pairs) > 1 else ("", "")
    alt_id, alt_key = thumb_id, thumb_pair_key
    if (alt_id, alt_key) == primary or (alt_id, alt_key) == secondary:
        alt_id, alt_key = "", ""
    return MediaSpec(
        kind="image",
        placeholder=PLACEHOLDERS[IMAGE_MESSAGE_TYPE],
        file_id=primary[0],
        key=primary[1],
        mid_file_id=secondary[0],
        mid_key=secondary[1],
        alt_file_id=alt_id,
        alt_key=alt_key,
        url=url,
        thumb_url=thumb_http,
        size=size,
        from_record=True,
    )


def _record_item(element: ET.Element, *, depth: int, max_items: int) -> ForwardItem:
    data_type = _record_data_type(element)
    sender = _record_plain_text(
        _direct_text(element, "sourcename") or _direct_text(element, "source_name")
    )
    time_text = _format_record_time(
        _direct_text(element, "sourcetime")
        or _direct_text(element, "source_time")
        or _direct_text(element, "time")
    )
    nested = _nested_forward_record(element, depth=depth, max_items=max_items)
    image_spec = _record_image_spec(element) if data_type == 2 else None
    return ForwardItem(
        data_type=data_type,
        text=_record_item_text(element, data_type),
        sender=sender[:64],
        time=time_text,
        nested=nested,
        images=(image_spec,) if image_spec is not None else (),
    )


def _record_from_element(
    element: ET.Element | None,
    *,
    depth: int,
    max_items: int,
) -> ForwardRecord | None:
    """从 ``recordinfo`` / ``recorditem`` / 扁平容器解析条目列表。"""
    if element is None:
        return None

    if _local_name(element.tag) == "recorditem":
        info = _direct_child(element, "recordinfo")
        if info is not None:
            return _record_from_element(info, depth=depth, max_items=max_items)
        if (
            _direct_child(element, "datalist") is None
            and _direct_child(element, "title") is None
            and _direct_child(element, "desc") is None
        ):
            # 真实报文常把整个 <recordinfo> 放进 CDATA；此时它只是文本。
            inner = _node_inner_xml(element)
            lower = inner.lower()
            if "<recordinfo" in lower or "<recorditem" in lower:
                return parse_forward_record(inner, depth=depth, max_items=max_items)
            return None

    title = _direct_text(element, "title") or _direct_text(element, "datatitle")
    desc = _direct_text(element, "desc") or _direct_text(element, "datadesc")
    datalist = _direct_child(element, "datalist")
    if datalist is not None:
        item_elements = [
            child for child in list(datalist) if _local_name(child.tag) == "dataitem"
        ]
    else:
        item_elements = [
            child for child in list(element) if _local_name(child.tag) == "dataitem"
        ]
    if not item_elements and not title and not desc:
        return None

    items = tuple(
        _record_item(child, depth=depth, max_items=max_items)
        for child in item_elements[:max_items]
    )
    declared = _record_int_attr(datalist, "count")
    return ForwardRecord(
        title=(title or "").strip(),
        desc=(desc or "").strip(),
        count=max(declared, len(item_elements)),
        items=items,
    )


def parse_forward_record(
    content: Any,
    *,
    depth: int = 0,
    max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> ForwardRecord | None:
    """从 appmsg/recorditem/recordinfo XML 里解析合并转发记录。

    纯解析、不发网络请求；XML 非法或没有记录条目时返回 None，由调用方
    保留 ``[聊天记录] 标题`` 占位。``depth`` 只允许一层嵌套。
    """
    if depth > 1:
        return None
    limit = _forward_max_items(max_items)
    text = normalize_xml(content)
    if not text:
        return None
    root = parse_xml(text)
    if root is None:
        return None

    info = find_element(root, "recordinfo")
    if info is not None:
        return _record_from_element(info, depth=depth, max_items=limit)

    item = find_element(root, "recorditem")
    if item is not None:
        record = _record_from_element(item, depth=depth, max_items=limit)
        if record is not None:
            return record
        inner = _node_inner_xml(item)
        if inner.strip() and inner.strip() != text.strip():
            return parse_forward_record(inner, depth=depth, max_items=limit)
        return None

    if _local_name(root.tag) in ("recordinfo", "recorditem"):
        return _record_from_element(root, depth=depth, max_items=limit)
    return None


def _forward_record_header(record: ForwardRecord) -> str:
    """嵌套记录使用的一行头部；顶层沿用现有的 ``[聊天记录] 标题`` 行。"""
    count = record.count or len(record.items)
    title = record.title or "聊天记录"
    if count:
        return f"[聊天记录] {title}（{count}条）"
    return f"[聊天记录] {title}"


def _forward_item_label(item: ForwardItem) -> str:
    sender = (item.sender or "").strip()
    time_text = (item.time or "").strip()
    if sender and time_text:
        return f"[{sender} {time_text}]"
    if sender:
        return f"[{sender}]"
    if time_text:
        return f"[{time_text}]"
    return ""


def _render_forward_item(item: ForwardItem, *, max_items: int) -> list[str]:
    label = _forward_item_label(item)
    if item.nested is not None:
        nested = item.nested
        lines = [f"- {label} {_forward_record_header(nested)}".strip()]
        shown = 0
        for child in nested.items:
            if shown >= max_items:
                break
            lines.extend(
                "  " + line
                for line in _render_forward_item(child, max_items=max_items)
            )
            shown += 1
        total = nested.count or len(nested.items)
        omitted = max(0, total - shown)
        if omitted:
            lines.append(f"  …（已省略 {omitted} 条）")
        return lines
    return [f"- {label} {item.text}".strip()]


def render_forward_record(
    record: ForwardRecord | None,
    *,
    max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> str:
    """把合并转发记录渲染成逐行文本；超过条目/长度上限时截断并标注。"""
    if record is None or not record.items:
        return ""
    limit = _forward_max_items(max_items)
    total = record.count or len(record.items)
    lines: list[str] = []
    used = 0
    shown = 0
    for item in record.items:
        if shown >= limit:
            break
        item_lines = _render_forward_item(item, max_items=limit)
        size = sum(len(line) + 1 for line in item_lines)
        if used + size > FORWARD_RECORD_MAX_TOTAL_CHARS:
            break
        lines.extend(item_lines)
        used += size
        shown += 1
    omitted = max(0, total - shown)
    if omitted:
        lines.append(f"…（已省略 {omitted} 条）")
    return "\n".join(lines)


def _forward_max_images(value: Any) -> int:
    """把 ``forward_record_max_images`` 夹在 0..硬上限；坏值回退默认。"""
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        parsed = DEFAULT_FORWARD_RECORD_MAX_IMAGES
    return max(0, min(parsed, FORWARD_RECORD_MAX_IMAGES_HARD_LIMIT))


def _forward_record_payload(
    content: Any,
    *,
    max_items: int,
) -> tuple[str, tuple[MediaSpec, ...]]:
    """解析、渲染一条记录并收集图片；任何异常都只返回空结果。"""
    try:
        record = parse_forward_record(content, max_items=max_items)
        if record is None:
            return "", ()
        return (
            render_forward_record(record, max_items=max_items),
            record.images(),
        )
    except Exception as exc:  # noqa: BLE001 - 记录解析失败绝不能丢消息
        logger.debug("wechat_golem: forward record parse failed: %s", exc)
        return "", ()


def _render_forward_payload(content: Any, *, max_items: int) -> str:
    """只取渲染文本（引用描述等不需要图片的场景）。"""
    return _forward_record_payload(content, max_items=max_items)[0]


def _member_display_name(info: Any) -> str:
    if isinstance(info, str):
        return info.strip()
    if isinstance(info, Mapping):
        for key in ("display_name", "nickname", "remark"):
            text = unwrap_string(info.get(key))
            if text:
                return text
    return ""


def _entry_ints(inbound: GolemInbound) -> tuple[int, int]:
    return _to_int(inbound.core_id), _to_int(inbound.new_id)


def _image_spec(
    content: str,
    *,
    message_id: int,
    new_id: int,
    sender: str,
) -> MediaSpec:
    """从 ``<img>`` XML 构造图片 MediaSpec。

    直接发图与引用图片共用：字段名照抄 WeChat 4.x 的 ``img`` 属性，
    没有 HTTP URL 时用 ``cdn*url``（不透明 file id）+ ``aeskey`` 走 Core 下载。
    """
    root = parse_xml(content)
    element = find_element(root, "img")
    if element is None:
        element = root if root is not None and _local_name(root.tag) == "img" else None

    def attr(name: str) -> str:
        return _attr(element, content, name)

    big = attr("cdnbigimgurl")
    mid = attr("cdnmidimgurl")
    thumb = attr("cdnthumburl")
    key = attr("aeskey") or attr("cdnbigimgaeskey")
    thumb_key = attr("cdnthumbaeskey") or attr("cdnthumbkey")
    big_id = _first_cdn_id(big)
    mid_id = _first_cdn_id(mid)
    thumb_id = _first_cdn_id(thumb)
    file_id = big_id or mid_id or thumb_id
    alt_file_id = thumb_id
    alt_key = thumb_key
    if not big_id and not mid_id and thumb_id:
        # 引用副本常只有缩略图字段（cdnthumburl + cdnthumbaeskey）却仍带
        # 原图 aeskey；主槽位落到缩略图时必须配缩略图自己的 key。
        key = thumb_key or key
    elif file_id and file_id == alt_file_id and not key:
        key = alt_key
    mid_key = attr("cdnmidimgaeskey") or key
    url = _first_http_url(big, mid, thumb)
    size = _to_int(
        attr("cdnbigimgsize") or attr("length") or attr("cdnthumblength")
    )
    return MediaSpec(
        kind="image",
        placeholder=PLACEHOLDERS[IMAGE_MESSAGE_TYPE],
        file_id=file_id,
        key=key,
        mid_file_id=mid_id if mid_id and mid_id != file_id else "",
        mid_key=mid_key if mid_id and mid_id != file_id else "",
        alt_file_id=alt_file_id if alt_file_id != file_id else "",
        alt_key=alt_key if alt_file_id != file_id else "",
        url=url,
        size=size,
        message_id=message_id,
        new_id=new_id,
        sender=sender or attr("fromusername"),
    )


def _parse_image(inbound: GolemInbound, content: str) -> ParsedInbound:
    message_id, new_id = _entry_ints(inbound)
    spec = _image_spec(
        content,
        message_id=message_id,
        new_id=new_id,
        sender=inbound.sender_id,
    )
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _voice_spec(
    content: str,
    *,
    message_id: int,
    new_id: int,
    sender: str,
) -> MediaSpec | None:
    root = parse_xml(content)
    element = find_element(root, "voicemsg")
    if element is None:
        element = (
            root
            if root is not None and _local_name(root.tag) == "voicemsg"
            else None
        )

    def attr(name: str) -> str:
        return _attr(element, content, name)

    length = _to_int(attr("length"))
    duration_ms = _to_int(attr("voicelength"))
    format_code = _to_int(attr("voiceformat"))
    cancelled = attr("cancelflag").lower() in ("1", "true", "yes")
    if cancelled or length <= 0:
        return None
    return MediaSpec(
        kind="voice",
        placeholder=PLACEHOLDERS[VOICE_MESSAGE_TYPE],
        size=length,
        message_id=message_id,
        new_id=new_id,
        sender=sender,
        duration_ms=duration_ms,
        format_code=format_code,
    )


def _parse_voice(inbound: GolemInbound, content: str) -> ParsedInbound:
    cancelled = attribute_text(content, "cancelflag").lower() in ("1", "true", "yes")
    placeholder = "[语音（已取消）]" if cancelled else PLACEHOLDERS[VOICE_MESSAGE_TYPE]
    message_id, new_id = _entry_ints(inbound)
    spec = _voice_spec(
        content,
        message_id=message_id,
        new_id=new_id,
        sender=inbound.sender_id,
    )
    if spec is None:
        return ParsedInbound(text=placeholder, media=[])
    return ParsedInbound(text=placeholder, media=[spec])


def _video_spec(content: str, *, sender: str) -> MediaSpec:
    root = parse_xml(content)
    element = find_element(root, "videomsg")
    if element is None:
        element = (
            root
            if root is not None and _local_name(root.tag) == "videomsg"
            else None
        )

    def attr(name: str) -> str:
        return _attr(element, content, name)

    url = attr("cdnvideourl")
    key = attr("aeskey")
    size = _to_int(attr("length"))
    duration_ms = _to_int(attr("playlength")) * 1000
    return MediaSpec(
        kind="video",
        placeholder=PLACEHOLDERS[VIDEO_MESSAGE_TYPE],
        file_id=_first_cdn_id(url),
        key=key,
        size=size,
        duration_ms=duration_ms,
        sender=sender,
    )


def _parse_video(inbound: GolemInbound, content: str) -> ParsedInbound:
    spec = _video_spec(content, sender=inbound.sender_id)
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _emoji_spec(content: str, *, sender: str) -> MediaSpec:
    root = parse_xml(content)
    element = find_element(root, "emoji")
    if element is None:
        element = root if root is not None and _local_name(root.tag) == "emoji" else None

    def attr(name: str) -> str:
        return _attr(element, content, name)

    url = _first_http_url(attr("cdnurl"), attr("encrypturl"), attr("thumburl"))
    size = _to_int(attr("len") or attr("androidlen"))
    return MediaSpec(
        kind="emoji",
        placeholder=PLACEHOLDERS[EMOJI_MESSAGE_TYPE],
        url=url,
        size=size,
        sender=sender or attr("fromusername"),
    )


def _parse_emoji(inbound: GolemInbound, content: str) -> ParsedInbound:
    spec = _emoji_spec(content, sender=inbound.sender_id)
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _describe_quoted(
    quoted_type: str,
    content: str,
    *,
    forward_record_render: bool = False,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> str:
    """把 ``refermsg`` 里被引用的内容渲染成可读文本。"""
    text = normalize_xml(content)
    kind = quoted_type.strip()
    if not text:
        return {
            "3": "[图片]",
            "34": "[语音]",
            "43": "[视频]",
            "47": "[表情]",
            "42": "[名片]",
            "49": "[应用消息]",
        }.get(kind, "[消息]")

    root = parse_xml(text)
    app = find_element(root, "appmsg")
    if app is not None:
        return _describe_appmsg_body(
            app,
            forward_record_render=forward_record_render,
            forward_record_max_items=forward_record_max_items,
            source=text,
        )
    if root is not None:
        tags = {_local_name(node.tag) for node in root.iter()}
        if "img" in tags:
            return "[图片]"
        if "voicemsg" in tags:
            return "[语音]"
        if "videomsg" in tags:
            return "[视频]"
        if "emoji" in tags:
            return "[表情]"
        if "recordinfo" in tags or "recorditem" in tags:
            # 引用副本可能只剩一个裸 <recordinfo>/<recorditem>。
            record = parse_forward_record(
                text,
                max_items=forward_record_max_items,
            )
            header = (
                _forward_record_header(record)
                if record is not None and (record.title or record.items)
                else "[聊天记录]"
            )
            if forward_record_render and record is not None:
                rendered = render_forward_record(
                    record,
                    max_items=forward_record_max_items,
                )
                if rendered:
                    return f"{header}\n{rendered}"
            return header
    if "<appmsg" in text.lower():
        # XML 不合法（例如 URL 里的 & 未转义）时按字段兜底。
        subtype = _to_int(embedded_text(text, "type"))
        title = embedded_text(text, "title")
        des = embedded_text(text, "des")
        url = embedded_text(text, "url") or embedded_text(text, "lowurl")
        if subtype == 6:
            name = title or embedded_text(text, "filename") or "file"
            return f"[文件] {name}"
        if subtype == 5:
            return _with_url(_prefixed("[链接]", title or des), url)
        if subtype in (51, 53, 63):
            label = "[直播]" if subtype in (53, 63) else "[视频号]"
            return _with_url(
                _prefixed(label, embedded_text(text, "nickname") or title or des),
                url,
            )
        if subtype == 57:
            return _with_url(title or des, url) or "[引用消息]"
        if subtype == FORWARD_RECORD_TYPE:
            header = _prefixed("[聊天记录]", title or des)
            if forward_record_render:
                rendered = _render_forward_payload(
                    text,
                    max_items=forward_record_max_items,
                )
                if rendered:
                    return f"{header}\n{rendered}"
            return header
        return _prefixed("[应用消息]", title or des)
    if kind in ("3", "34", "43", "47", "42"):
        return {
            "3": "[图片]",
            "34": "[语音]",
            "43": "[视频]",
            "47": "[表情]",
            "42": "[名片]",
        }[kind]
    if kind == "49":
        return "[应用消息]"
    # 纯文本引用：去掉残留的发送者前缀和首尾空白。
    text = _strip_sender_prefix(text)
    if text.lstrip().startswith("<"):
        return "[消息]"
    return text.strip() or "[消息]"


def _quote_is_forward_card(quoted_type: str, content: str) -> bool:
    """判断被引用内容是不是一条合并转发记录（appmsg type=19）。"""
    normalized = normalize_xml(content)
    if not normalized:
        return _to_int(quoted_type) == FORWARD_RECORD_TYPE
    root = parse_xml(normalized)
    app = find_element(root, "appmsg")
    if app is not None and _to_int(_direct_text(app, "type")) == FORWARD_RECORD_TYPE:
        return True
    if _to_int(quoted_type) == FORWARD_RECORD_TYPE:
        return True
    lower = normalized.lower()
    if "<recordinfo" in lower or "<recorditem" in lower:
        # 引用副本可能只剩一个裸 <recordinfo>/<recorditem>。
        return True
    if "<appmsg" in lower:
        # 外围 XML 损坏时按字段兜底，只要子类型明确是 19 仍是合并转发卡片。
        return _to_int(embedded_text(normalized, "type")) == FORWARD_RECORD_TYPE
    return False


def _forward_copy_has_items(content: str) -> bool:
    """引用副本本身是否已经带了可渲染的转发条目（不是空壳/仅预览）。"""
    normalized = normalize_xml(content)
    if not normalized:
        return False
    try:
        record = parse_forward_record(normalized)
    except Exception:  # noqa: BLE001 - 解析失败按缺条目处理
        return False
    return bool(record is not None and record.items)


def _quote_needs_forward_lookup(
    quoted_type: str,
    content: str,
    described_text: str,
) -> bool:
    """判断被引用内容是否是缺少正文的合并转发卡片。

    引用副本里的 ``refermsg/content`` 可能只剩空的 ``<recorditem>`` 或
    ``<datalist count="0"/>``，也可能整体为空/退化成 ``[应用消息]`` 占位，
    需要按引用消息 id 回查原文正文与图片。副本本身已带完整条目时保持沿用
    副本文本，不触发正文替换。
    """
    text = (described_text or "").strip()
    if not text:
        return False
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if text == "[聊天记录]" or text.startswith("[聊天记录] "):
        return not _forward_copy_has_items(content)
    if _to_int(quoted_type) == APP_MESSAGE_TYPE:
        if text == "[应用消息]":
            return True
        if len(lines) == 1 and text.startswith("[应用消息 type="):
            return True
    if len(lines) != 1:
        return False
    if not _quote_is_forward_card(quoted_type, content):
        return False
    return text in (
        "[应用消息]",
        "[引用消息]",
        "[聊天记录]",
        "[消息]",
    )


def _parse_quote(
    root: ET.Element | None,
    *,
    raw_content: Any = "",
    self_id: str,
    self_wxid: str,
    members: Mapping[str, Any] | None,
    forward_record_render: bool = False,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> QuoteInfo | None:
    refer = find_element(root, "refermsg")
    if refer is None:
        # 外围 appmsg XML 可能因未转义的 & 等字符整体解析失败；仍从原文
        # 恢复 refermsg，避免引用合并转发整段丢失。
        refer = _fallback_refermsg(raw_content)
    if refer is None:
        return None
    quoted_type = _direct_text(refer, "type")
    raw_ids = (
        _direct_text(refer, "svrid"),
        _direct_text(refer, "newid"),
        _direct_text(refer, "new_id"),
    )
    # "0" 是微信的占位值，不能当成消息 ID（否则 Reply.id 会变成 "0"，
    # 下游按归档反查被引用图片时直接失效）。
    message_id = next(
        (item for item in raw_ids if item and item != "0"),
        "",
    )
    lookup_message_ids = tuple(
        dict.fromkeys(item for item in raw_ids if item and item != "0")
    )
    display_name = _direct_text(refer, "displayname")
    content = _node_inner_xml(_direct_child(refer, "content"))
    text = _describe_quoted(
        quoted_type,
        content,
        forward_record_render=forward_record_render,
        forward_record_max_items=forward_record_max_items,
    )
    forward_placeholder = _quote_needs_forward_lookup(
        quoted_type,
        content,
        text,
    )
    forward_record = _quote_is_forward_card(quoted_type, content)
    media_kind, media = _quoted_media(
        refer,
        quoted_type,
        content,
        self_id=self_id,
        self_wxid=self_wxid,
        members=members,
        forward_record_render=forward_record_render,
        forward_record_max_items=forward_record_max_items,
    )

    sender = _quote_sender(refer)
    sender_id = sender
    if self_wxid and sender == self_wxid:
        # AstrBot 的引用唤醒规则比较 Reply.sender_id 与 event.get_self_id()，
        # 后者是适配器 ID；机器人自己发的消息必须归一化成 self_id。
        sender_id = self_id
    name = display_name or _member_display_name(
        members.get(sender) if members and sender else None
    )
    name = name or sender_id
    return QuoteInfo(
        message_id=message_id or "0",
        sender_id=sender_id,
        sender_name=name,
        text=text,
        quoted_type=quoted_type.strip(),
        media_kind=media_kind,
        media=media,
        lookup_message_ids=lookup_message_ids,
        forward_record=forward_record,
        forward_placeholder=forward_placeholder,
    )


def _describe_appmsg_body(
    app: ET.Element,
    *,
    forward_record_render: bool = False,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
    source: str = "",
) -> str:
    subtype = _to_int(_direct_text(app, "type"))
    title = _direct_text(app, "title")
    des = _direct_text(app, "des")
    url = _direct_text(app, "url") or _direct_text(app, "lowurl")
    if subtype == 6:
        attach = _direct_child(app, "appattach")
        name = title or _direct_text(attach, "filename") or "file"
        return f"[文件] {name}"
    if subtype == 5:
        return _with_url(_prefixed("[链接]", title or des), url)
    if subtype == 57:
        return _with_url(_prefixed("", title) or _prefixed("", des), url) or "[引用消息]"
    if subtype in (51, 53, 63):
        feed = _direct_child(app, "finderFeed")
        nickname = _direct_text(feed, "nickname")
        desc = _direct_text(feed, "desc")
        label = "[直播]" if subtype in (53, 63) else "[视频号]"
        return _with_url(_prefixed(label, nickname or title or des), url)
    if subtype in (33, 36):
        name = _direct_text(_direct_child(app, "weappinfo"), "appname") or title
        return _prefixed("[小程序]", name)
    if subtype == FORWARD_RECORD_TYPE:
        header = _prefixed("[聊天记录]", title)
        if not forward_record_render:
            return header
        raw = source
        if not raw:
            try:
                raw = ET.tostring(app, encoding="unicode")
            except (TypeError, ValueError):
                raw = ""
        rendered = _render_forward_payload(
            raw,
            max_items=forward_record_max_items,
        )
        return f"{header}\n{rendered}" if rendered else header
    if subtype in (2000, 2001):
        label = "[转账]" if subtype == 2000 else "[红包]"
        return _prefixed(label, title or des)
    label = "[应用消息]" if subtype == 0 else f"[应用消息 type={subtype}]"
    return _prefixed(label, title or des)


_QUOTED_KIND_BY_TYPE = {
    IMAGE_MESSAGE_TYPE: "image",
    VOICE_MESSAGE_TYPE: "voice",
    VIDEO_MESSAGE_TYPE: "video",
    EMOJI_MESSAGE_TYPE: "emoji",
    APP_MESSAGE_TYPE: "app",
}


def _quoted_media(
    refer: ET.Element,
    quoted_type: str,
    content: str,
    *,
    self_id: str,
    self_wxid: str,
    members: Mapping[str, Any] | None,
    forward_record_render: bool = False,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> tuple[str, tuple[MediaSpec, ...]]:
    """从 ``refermsg/content`` 恢复被引用媒体（与 wx-bot 的 ParseQuote 同思路）。

    WeChat 4.x 的 ``content`` 是转义后的整段 XML；图片里 ``<img>`` 的字段与
    直接入站完全一致，因此直接复用同一套 ``MediaSpec`` 构造与下载链路。
    下方始终返回 ``(media_kind, specs)``：拿不到可下载字段时 specs 为空，
    但仍要告诉下游「被引用的是一张图片」。
    """
    kind = _QUOTED_KIND_BY_TYPE.get(_to_int(quoted_type), "")
    message_id = _to_int(
        _non_zero_text(refer, "svrid", "newid", "new_id")
    )
    new_id = _to_int(_non_zero_text(refer, "newid", "new_id"))
    sender = _quote_sender(refer)
    text = normalize_xml(content)
    if not text:
        return kind, ()

    if kind == "image":
        return kind, (
            _image_spec(
                text,
                message_id=message_id,
                new_id=new_id,
                sender=sender,
            ),
        )
    if kind == "voice":
        spec = _voice_spec(
            text,
            message_id=message_id,
            new_id=new_id,
            sender=sender,
        )
        return kind, ((spec,) if spec else ())
    if kind == "video":
        return kind, (_video_spec(text, sender=sender),)
    if kind == "emoji":
        return kind, (_emoji_spec(text, sender=sender),)
    if kind == "app":
        # 被引用的文件/链接卡片也是 appmsg；只借它的媒体解析，
        # 并且不再递归解析它内部的 refermsg（不可能无限嵌套）。
        quoted = GolemInbound(
            message_type=APP_MESSAGE_TYPE,
            content=text,
            sender_id=sender,
            sender_name=_direct_text(refer, "displayname"),
            receiver_id="",
            receiver_name="",
            room_id="",
            room_name="",
            timestamp=0,
            message_id=str(message_id or 0),
            new_id=str(new_id or ""),
            core_id=str(message_id or ""),
            raw={},
        )
        parsed = _parse_appmsg(
            quoted,
            text,
            self_id=self_id,
            self_wxid=self_wxid,
            members=members,
            parse_quote=False,
            forward_record_render=forward_record_render,
            forward_record_max_items=forward_record_max_items,
        )
        specs = tuple(parsed.media)
        if specs:
            return specs[0].kind, specs
        if parsed.record_images:
            # 引用副本本身就带完整 recorditem 时，条目里的图片直接可下载；
            # media_kind 仍保持 app，避免下游把「引用的转发」当成一张图片。
            return kind, parsed.record_images
        return kind, ()
    # 纯文本引用（type=1 或缺省）没有可下载媒体。
    return ("text" if text else kind), ()


def _parse_appmsg(
    inbound: GolemInbound,
    content: str,
    *,
    self_id: str,
    self_wxid: str,
    members: Mapping[str, Any] | None,
    parse_quote: bool = True,
    forward_record_render: bool = False,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> ParsedInbound:
    root = parse_xml(content)
    app = find_element(root, "appmsg")
    if app is None and root is not None and _local_name(root.tag) == "appmsg":
        app = root
    quote = (
        _parse_quote(
            root,
            raw_content=content,
            self_id=self_id,
            self_wxid=self_wxid,
            members=members,
            forward_record_render=forward_record_render,
            forward_record_max_items=forward_record_max_items,
        )
        if parse_quote
        else None
    )
    if app is None and "<appmsg" not in normalize_xml(content).lower():
        return ParsedInbound(
            text=PLACEHOLDERS[APP_MESSAGE_TYPE],
            media=[],
            quote=quote,
        )

    attach = _direct_child(app, "appattach") if app is not None else None

    def field(tag: str) -> str:
        value = _direct_text(app, tag) if app is not None else ""
        return value or embedded_text(content, tag)

    def attach_field(tag: str) -> str:
        value = _direct_text(attach, tag) if attach is not None else ""
        return (
            value
            or embedded_text(content, tag)
            or attribute_text(content, tag)
        )

    subtype = _to_int(field("type"))
    title = field("title")
    des = field("des")
    url = field("url") or field("lowurl")

    if subtype == 74 and not (attach_field("cdnattachurl") or attach_field("aeskey")):
        # 微信 4.x 发文件前会先推一条 type=74 的“文件上传通知”：只有
        # totallen/fileext/fileuploadtoken/status，没有 cdnattachurl 和
        # aeskey，真正的文件卡片随后以 type=6 推送（overwrite_newmsgid
        # 指回这条通知）。它没有可下载内容，直接丢弃，避免同一文件产生
        # 两条 AstrBot 事件。
        return ParsedInbound(text="", skip=True)

    if subtype == 6:
        filename = attach_field("filename")
        ext = attach_field("fileext")
        name = (title or filename or "file").strip()
        if ext and "." not in Path(name).name:
            name = f"{name}.{ext.lstrip('.')}"
        text = f"[文件] {name}"
        spec = MediaSpec(
            kind="file",
            placeholder=text,
            file_id=_first_cdn_id(attach_field("cdnattachurl")),
            key=attach_field("aeskey"),
            size=_to_int(attach_field("totallen") or attach_field("filesize")),
            name=name,
            ext=ext,
            sender=inbound.sender_id,
        )
        return ParsedInbound(text=text, media=[spec], quote=quote)

    if subtype == 5:
        text = _with_url(_prefixed("[链接]", title or des), url)
        return ParsedInbound(text=text, media=[], quote=quote)

    if subtype in (51, 53, 63):
        feed = _direct_child(app, "finderFeed") if app is not None else None
        nickname = (
            _direct_text(feed, "nickname") if feed is not None else ""
        ) or embedded_text(content, "nickname")
        desc = (
            _direct_text(feed, "desc") if feed is not None else ""
        ) or embedded_text(content, "desc")
        label = "[直播]" if subtype in (53, 63) else "[视频号]"
        text = _prefixed(label, nickname or title or des)
        if desc and desc != nickname:
            text = f"{text}：{desc}"
        text = _with_url(text, url)
        return ParsedInbound(text=text, media=[], quote=quote)

    if subtype == 57:
        # 57 是“引用/转发”类 appmsg：title 是用户补的文字，refermsg 是被引用内容。
        text = _prefixed("", title) or _prefixed("", des)
        text = _with_url(text, url)
        if not text:
            text = "[引用消息]"
        return ParsedInbound(text=text, media=[], quote=quote)

    if subtype == FORWARD_RECORD_TYPE:
        # 合并转发：文本逐条渲染，占位 `[图片]` 位置不动；图片条目另走
        # 下载链路，由 build_rich_message 附在正文之后。
        header = _prefixed(
            "[聊天记录]",
            title if app is not None else (title or des),
        )
        rendered = ""
        record_images: tuple[MediaSpec, ...] = ()
        if forward_record_render:
            rendered, record_images = _forward_record_payload(
                content,
                max_items=forward_record_max_items,
            )
        text = f"{header}\n{rendered}" if rendered else header
        return ParsedInbound(
            text=text,
            media=[],
            quote=quote,
            record_images=record_images,
            is_forward_record=True,
        )

    if app is not None:
        text = _describe_appmsg_body(
            app,
            forward_record_render=forward_record_render,
            forward_record_max_items=forward_record_max_items,
            source=content,
        )
    else:
        label = "[应用消息]" if subtype == 0 else f"[应用消息 type={subtype}]"
        text = _prefixed(label, title or des)
    return ParsedInbound(text=text, media=[], quote=quote)


def _same_account(left: str, right: str) -> bool:
    """比较两个微信号；大小写和首尾空白都不敏感。"""
    return left.strip().casefold() == right.strip().casefold()


def parse_mentions(
    raw: Mapping[str, Any],
    members: Mapping[str, Any] | None = None,
    *,
    self_id: str = "",
    self_wxid: str = "",
) -> list[tuple[str, str]]:
    """从 ``source/atuserlist`` 或已解析的 ``remind`` 提取被 @ 的成员。

    ``atuserlist`` 和 ``remind`` 两条路径拿到的都是微信 wxid；AstrBot 的
    @ 唤醒规则比较 ``At.qq`` 与 ``event.get_self_id()``（平台实例 ID），
    所以 @ 到机器人自己时要归一化成 ``self_id``。其它成员保持 wxid 不动。
    拿不到 ``self_wxid`` 或 ``self_id`` 时保持原值并记 debug 日志。
    """
    values: list[str] = []
    remind = raw.get("remind")
    if isinstance(remind, (list, tuple, set)):
        values.extend(str(item) for item in remind)
    elif remind:
        values.extend(str(remind).replace(";", ",").split(","))

    source = unwrap_string(raw.get("source"))
    if source:
        root = parse_xml(source)
        if root is not None:
            for node in root.iter():
                if _local_name(node.tag) == "atuserlist":
                    values.extend(_node_text(node).replace(";", ",").split(","))
        if not values:
            for match in re.finditer(
                r"(?is)<atuserlist[^>]*>(.*?)</atuserlist>",
                normalize_xml(source),
            ):
                values.append(html.unescape(re.sub(r"<[^>]+>", "", match.group(1))))

    normalized_self = (self_wxid or "").strip()
    normalized_self_id = (self_id or "").strip()
    if values and not normalized_self:
        logger.debug(
            "wechat_golem(%s): mention list present but self_wxid unknown; "
            "At.qq keeps the raw wxid.",
            normalized_self_id or "?",
        )

    result: list[tuple[str, str]] = []
    seen: set[str] = set()
    for value in values:
        for item in str(value).replace("\n", ",").split(","):
            username = item.strip()
            if not username or username in seen:
                continue
            seen.add(username)
            at_qq = username
            if normalized_self and _same_account(username, normalized_self):
                if normalized_self_id:
                    at_qq = normalized_self_id
                else:
                    logger.debug(
                        "wechat_golem(?): mention resolves to self_wxid=%s "
                        "but self_id is empty; At.qq keeps the raw wxid.",
                        normalized_self,
                    )
            info = members.get(username) if members else None
            result.append((at_qq, _member_display_name(info)))
    return result


def mention_components(
    inbound: GolemInbound,
    members: Mapping[str, Any] | None = None,
    *,
    self_id: str = "",
    self_wxid: str = "",
) -> list[At]:
    return [
        At(qq=username, name=name)
        for username, name in parse_mentions(
            inbound.raw,
            members,
            self_id=self_id,
            self_wxid=self_wxid,
        )
    ]


def parse_rich_inbound(
    inbound: GolemInbound,
    *,
    self_id: str,
    self_wxid: str = "",
    members: Mapping[str, Any] | None = None,
    forward_record_render: bool = True,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
) -> ParsedInbound:
    """把一条非文本入站消息解析成文本/附件/引用/@ 成员。"""
    message_type = inbound.message_type
    content = inbound.content
    if message_type in (None, TEXT_MESSAGE_TYPE):
        parsed = ParsedInbound(text=content)
    elif message_type == IMAGE_MESSAGE_TYPE:
        parsed = _parse_image(inbound, content)
    elif message_type == VOICE_MESSAGE_TYPE:
        parsed = _parse_voice(inbound, content)
    elif message_type == VIDEO_MESSAGE_TYPE:
        parsed = _parse_video(inbound, content)
    elif message_type == EMOJI_MESSAGE_TYPE:
        parsed = _parse_emoji(inbound, content)
    elif message_type == APP_MESSAGE_TYPE:
        parsed = _parse_appmsg(
            inbound,
            content,
            self_id=self_id,
            self_wxid=self_wxid,
            members=members,
            forward_record_render=forward_record_render,
            forward_record_max_items=forward_record_max_items,
        )
    else:
        parsed = ParsedInbound(text=placeholder_for_type(message_type))
    parsed.mentions = parse_mentions(
        inbound.raw,
        members,
        self_id=self_id,
        self_wxid=self_wxid,
    )
    return parsed


# ------------------------------------------------------------- 下载与落盘


def _image_extension(data: bytes, content_type: str) -> str:
    mime = (content_type or "").split(";", 1)[0].strip().lower()
    if mime in _IMG_EXTENSIONS:
        return _IMG_EXTENSIONS[mime]
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if data.startswith(b"BM"):
        return ".bmp"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    return ".jpg"


def _looks_like_image(data: bytes, content_type: str) -> bool:
    if (content_type or "").lower().startswith("image/"):
        return True
    return data.startswith(
        (b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"\xff\xd8\xff", b"BM")
    ) or (len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP")


_IMAGE_FORMAT_MIME = {
    "JPEG": "image/jpeg",
    "PNG": "image/png",
    "GIF": "image/gif",
    "WEBP": "image/webp",
    "BMP": "image/bmp",
    "TIFF": "image/tiff",
}
_IMAGE_DECODE_LOCK = threading.Lock()


def _probe_image_mime(data: bytes) -> str:
    """按 AstrBot 模型输入准备的方式完整解码图片，返回 MIME。"""
    if PILImage is None:
        raise RuntimeError("Pillow unavailable")
    # 与截断修复共用一个锁：LOAD_TRUNCATED_IMAGES 是 Pillow 的进程级开关，
    # 修复期间不能让其它线程的严格校验误放行截断图片。
    with _IMAGE_DECODE_LOCK:
        with PILImage.open(io.BytesIO(data)) as image:
            image.load()
            # AstrBot 对多帧图片会逐帧做 montage；这里也把所有帧完整解码，
            # 避免首帧正常、后续帧截断的 GIF/WebP 再次在模型输入阶段失败。
            try:
                frame_count = int(getattr(image, "n_frames", 1) or 1)
            except Exception:  # noqa: BLE001
                frame_count = 1
            for index in range(1, min(frame_count, 1000)):
                image.seek(index)
                image.load()
            image.seek(0)
            fmt = (image.format or "").upper()
            if fmt in ("JPEG", "PNG"):
                exif = image.getexif()
                if exif and exif.get(274, 1) != 1 and PILImageOps is not None:
                    transposed = PILImageOps.exif_transpose(image)
                    try:
                        transposed.load()
                    finally:
                        transposed.close()
            return _IMAGE_FORMAT_MIME.get(fmt, "")


def _repair_truncated_image(data: bytes) -> tuple[bytes, str] | None:
    """尽力用 Pillow 把截断图片重编码成完整 JPEG/PNG；失败返回 None。"""
    if PILImage is None or PILImageFile is None:
        return None
    with _IMAGE_DECODE_LOCK:
        previous = bool(getattr(PILImageFile, "LOAD_TRUNCATED_IMAGES", False))
        PILImageFile.LOAD_TRUNCATED_IMAGES = True
        try:
            with PILImage.open(io.BytesIO(data)) as image:
                image.load()
                has_alpha = "A" in image.getbands() or "transparency" in image.info
                prepared = image.convert("RGBA" if has_alpha else "RGB")
                try:
                    if PILImageOps is not None:
                        oriented = PILImageOps.exif_transpose(prepared)
                        if oriented is not prepared:
                            prepared.close()
                            prepared = oriented
                    buffer = io.BytesIO()
                    if has_alpha:
                        prepared.save(buffer, format="PNG", optimize=True)
                        mime = "image/png"
                    else:
                        prepared.save(buffer, format="JPEG", quality=90, optimize=True)
                        mime = "image/jpeg"
                    result = buffer.getvalue()
                    if not result:
                        return None
                    return result, mime
                finally:
                    prepared.close()
        except Exception:  # noqa: BLE001 - 严重损坏无法修复时退回跳过
            return None
        finally:
            PILImageFile.LOAD_TRUNCATED_IMAGES = previous


def _validate_image_bytes(
    data: bytes,
    content_type: str,
) -> tuple[bytes, str, bool]:
    """校验下载到的图片可被完整解码。

    返回 ``(bytes, content_type, repaired)``；通过完整解码时原样返回，截断/
    损坏但可修复时返回重编码后的图片（``repaired=True``），不可用时抛
    ``ValueError``。AstrBot 的 ``prepare_model_image`` 会完整 ``load()``，
    截断 JPEG 只检查魔数会被漏过，最终在模型输入准备阶段被当作 OSError 跳过。
    """
    if not data or not _looks_like_image(data, content_type):
        raise ValueError("downloaded image is empty or not an image")
    if PILImage is None:
        return data, content_type, False
    try:
        detected = _probe_image_mime(data)
    except Exception as strict_exc:  # noqa: BLE001 - 截断/损坏图片可能抛各种异常
        repaired = _repair_truncated_image(data)
        if repaired is None:
            raise ValueError(
                f"image decode failed ({type(strict_exc).__name__})"
            ) from strict_exc
        logger.warning(
            "wechat_golem: image failed full decode (%s); re-encoded %d bytes",
            type(strict_exc).__name__,
            len(repaired[0]),
        )
        return repaired[0], repaired[1], True
    return data, detected or content_type, False


def safe_filename(name: str, fallback: str = "file.bin") -> str:
    base = Path(str(name or "")).name.strip()
    base = base.replace("\x00", "").replace("/", "_").replace("\\", "_")
    if not base or base in (".", ".."):
        return fallback
    return base


class InboundMediaService:
    """入站附件下载、落盘与清理。"""

    def __init__(
        self,
        client: Any,
        *,
        adapter_id: str = "wechat_golem",
        root: Path | str | None = None,
        cache_max_bytes: int = DEFAULT_CACHE_MAX_BYTES,
        cache_ttl_s: int = DEFAULT_CACHE_TTL_S,
        forward_index_root: Path | str | None = None,
    ) -> None:
        self.client = client
        self.adapter_id = adapter_id
        if root:
            self.root = Path(root)
        else:
            try:
                plugin_data = Path(get_astrbot_plugin_data_path())
            except Exception:  # noqa: BLE001 - 宿主未就绪时退回当前目录下的 data
                plugin_data = Path.cwd() / "data" / "plugin_data"
            self.root = plugin_data / "wechat_golem" / "inbound"
        self.cache_max_bytes = max(1, int(cache_max_bytes))
        self.cache_ttl_s = max(0, int(cache_ttl_s))
        self._last_prune = 0.0
        # 近似已用字节数：落盘时累加、prune 后按实际统计重置。用于判断
        # 是否真的超过上限，只有超限时才强制 prune（避免每次落盘全目录扫描）。
        self._total_bytes = 0
        self._state_lock = threading.RLock()
        # 索引不能放进 inbound 目录：prune() 会按 TTL 删除那里的一切文件。
        # 永远写适配器自己的 ``<plugin_data>/wechat_golem/forward_records``，
        # 不探测/不读取其它插件的目录，也不替未安装的插件建目录。
        default_root = self.root.parent / "forward_records"
        index_root = Path(forward_index_root) if forward_index_root else default_root
        self.forward_index = ForwardImageIndex(index_root)

    def _directory(self, kind: str) -> Path:
        directory = self.root / kind
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _save(
        self,
        kind: str,
        data: bytes,
        *,
        name_hint: str,
        fallback_ext: str,
    ) -> Path:
        safe_name = safe_filename(name_hint, f"{kind}{fallback_ext}")
        stem = Path(safe_name).stem or kind
        suffix = Path(safe_name).suffix or fallback_ext
        target = self._directory(kind) / f"{uuid.uuid4().hex}_{stem}{suffix}"
        target.write_bytes(data)
        with self._state_lock:
            self._total_bytes += len(data)
            over_limit = self._total_bytes > self.cache_max_bytes
        try:
            # 仅在超限时强制清理；未超限时仍受 prune 自身的 60 秒节流约束。
            self.prune(force=over_limit)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响消息投递
            logger.debug("wechat_golem: media prune failed: %s", exc)
        return target

    def prune(self, *, force: bool = False) -> None:
        """按总量和 TTL 清理旧文件；每 60 秒最多执行一次（force 除外）。"""
        with self._state_lock:
            now_monotonic = time.monotonic()
            if not force and now_monotonic - self._last_prune < PRUNE_INTERVAL_S:
                return
            self._last_prune = now_monotonic
            if not self.root.exists():
                self._total_bytes = 0
                return

            now = time.time()
            files: list[tuple[float, int, Path]] = []
            total = 0
            try:
                entries = list(self.root.rglob("*"))
            except OSError as exc:  # 清理失败不能影响消息投递
                logger.debug("wechat_golem: media prune scan failed: %s", exc)
                return
            for path in entries:
                try:
                    if not path.is_file():
                        continue
                    stat = path.stat()
                except OSError:
                    continue
                files.append((stat.st_mtime, stat.st_size, path))
                total += stat.st_size

            if self.cache_ttl_s > 0:
                kept: list[tuple[float, int, Path]] = []
                for entry in files:
                    mtime, size, path = entry
                    if now - mtime <= self.cache_ttl_s:
                        kept.append(entry)
                        continue
                    try:
                        path.unlink()
                        total -= size
                    except OSError:
                        continue
                files = kept

            if total > self.cache_max_bytes:
                for _, size, path in sorted(files, key=lambda item: item[0]):
                    if total <= self.cache_max_bytes:
                        break
                    try:
                        path.unlink()
                        total -= size
                    except OSError:
                        continue
            self._total_bytes = max(0, total)

    async def _download_image(
        self,
        spec: MediaSpec,
        *,
        max_bytes: int = MAX_IMAGE_BYTES,
    ) -> tuple[bytes, str]:
        """按主图 → 中图 → 缩略图 → 外链 → 消息 id 的顺序取图。"""
        limit = max(1, int(max_bytes))
        errors: list[str] = []
        repaired_fallback: tuple[bytes, str] | None = None
        last_exception: Exception | None = None

        async def _attempt(source: str, loader: Any) -> tuple[bytes, str] | None:
            nonlocal repaired_fallback, last_exception
            last_exception = None
            try:
                data, content_type = await loader()
            except Exception as exc:  # noqa: BLE001 - 继续尝试下一种来源
                last_exception = exc
                errors.append(f"{source}: {type(exc).__name__}: {exc}")
                return None
            if len(data) > limit:
                errors.append(f"{source}: image too large ({len(data)} > {limit})")
                return None
            try:
                data, content_type, repaired = await asyncio.to_thread(
                    _validate_image_bytes, data, content_type
                )
            except Exception as exc:  # noqa: BLE001 - 截断/损坏则换下一个来源
                errors.append(f"{source}: {exc}")
                return None
            if repaired:
                if repaired_fallback is None:
                    repaired_fallback = (data, content_type)
                errors.append(f"{source}: image truncated/corrupt")
                return None
            return data, content_type

        pairs: list[tuple[str, str]] = []
        for file_id, key in (
            (spec.file_id, spec.key),
            (spec.mid_file_id, spec.mid_key),
            (spec.alt_file_id, spec.alt_key),
        ):
            if file_id and key and (file_id, key) not in pairs:
                pairs.append((file_id, key))
        for file_id, key in pairs:
            result = await _attempt(
                f"cdn:{file_id[:8]}",
                lambda fid=file_id, k=key: self.client.download_cdn_media(
                    "image",
                    fid,
                    k,
                    max_bytes=limit,
                ),
            )
            if result is not None:
                return result
        for url in (spec.url, spec.thumb_url):
            if not url or not _is_public_http_url(url):
                continue
            result = await _attempt(
                "external",
                lambda target=url: self.client.download_external(
                    target,
                    max_bytes=limit,
                ),
            )
            if result is not None:
                return result
        if spec.message_id or spec.new_id:
            identities: list[tuple[int, int]] = []

            def add_identity(message_id: int, new_id: int) -> None:
                pair = (max(0, int(message_id)), max(0, int(new_id)))
                if pair != (0, 0) and pair not in identities:
                    identities.append(pair)

            # 引用副本的 svrid 常等于原消息的 Core new_id 而不是 Core id；
            # 主身份失败后按单个身份再试，避免把 svrid 错放进 id 槽位。
            add_identity(spec.message_id, spec.new_id)
            add_identity(0, spec.message_id)
            add_identity(0, spec.new_id)
            senders: list[str] = []
            for value in (spec.sender, spec.alt_sender):
                text = (value or "").strip()
                if text and text not in senders:
                    senders.append(text)
            if identities and not senders:
                errors.append("message: missing sender")
            endpoint_missing = False
            for sender_index, sender in enumerate(senders, 1):
                for message_id, new_id in identities:
                    result = await _attempt(
                        f"message:{message_id}/{new_id}#{sender_index}",
                        lambda mid=message_id, nid=new_id, snd=sender: (
                            self.client.download_message_image(
                                mid,
                                nid,
                                snd,
                                spec.size,
                                max_bytes=limit,
                            )
                        ),
                    )
                    if result is not None:
                        return result
                    # Core 没有这个接口（HTTP 404/405/501）时，换身份重试没意义。
                    if getattr(last_exception, "code", None) in (404, 405, 501):
                        endpoint_missing = True
                        break
                if endpoint_missing:
                    break
        if repaired_fallback is not None:
            logger.warning(
                "wechat_golem: all image sources failed strict decode; "
                "using repaired image fallback"
            )
            return repaired_fallback
        raise RuntimeError(
            "image download failed: " + ("; ".join(errors) or "no source")
        )

    async def materialize(
        self,
        spec: MediaSpec,
        *,
        max_bytes: int | None = None,
    ) -> Any | None:
        """下载一个附件并返回 AstrBot 组件；失败抛异常由上层降级。

        ``max_bytes`` 只用于图片（转发记录里的单张体积上限）；为 ``None``
        时沿用默认的 ``MAX_IMAGE_BYTES``。``spec.local_path`` 命中现存文件
        时直接复用，省一次 CDN 下载（转发记录的图片会把它写进本地索引）。
        """
        if spec.kind == "image":
            if spec.local_path:
                cached = Path(spec.local_path)
                try:
                    if cached.is_file() and cached.stat().st_size > 0:
                        return Image.fromFileSystem(str(cached))
                except OSError:
                    pass
            data, content_type = await self._download_image(
                spec,
                max_bytes=max_bytes or MAX_IMAGE_BYTES,
            )
            if not data or not _looks_like_image(data, content_type):
                raise RuntimeError("downloaded image is empty or not an image")
            ext = _image_extension(data, content_type)
            path = await asyncio.to_thread(
                self._save, "images", data,
                name_hint=f"image{ext}", fallback_ext=ext,
            )
            return Image.fromFileSystem(str(path))

        if spec.kind == "emoji":
            if not spec.url or not _is_public_http_url(spec.url):
                raise RuntimeError("emoji has no public download URL")
            data, content_type = await self.client.download_external(
                spec.url,
                max_bytes=MAX_EMOJI_BYTES,
            )
            data, content_type, _repaired = await asyncio.to_thread(
                _validate_image_bytes, data, content_type
            )
            ext = _image_extension(data, content_type)
            path = await asyncio.to_thread(
                self._save, "emojis", data,
                name_hint=f"emoji{ext}", fallback_ext=ext,
            )
            return Image.fromFileSystem(str(path))

        if spec.kind == "voice":
            ext, _mime = _VOICE_ENCODINGS.get(spec.format_code, (".silk", "audio/silk"))
            data, _ = await self.client.download_voice(
                spec.message_id,
                spec.new_id,
                spec.size,
                name=f"voice{ext}",
                max_bytes=MAX_VOICE_BYTES,
            )
            if not data:
                raise RuntimeError("downloaded voice is empty")
            path = await asyncio.to_thread(
                self._save, "voices", data,
                name_hint=f"voice{ext}", fallback_ext=ext,
            )
            return Record.fromFileSystem(str(path), text=None)

        if spec.kind == "video":
            data, _ = await self.client.download_cdn_media(
                "video",
                spec.file_id,
                spec.key,
                name="video.mp4",
                max_bytes=MAX_VIDEO_BYTES,
            )
            if not data:
                raise RuntimeError("downloaded video is empty")
            path = await asyncio.to_thread(
                self._save,
                "videos",
                data,
                name_hint="video.mp4",
                fallback_ext=".mp4",
            )
            return Video.fromFileSystem(str(path))

        if spec.kind == "file":
            name = safe_filename(spec.name, "file.bin")
            data, _ = await self.client.download_cdn_media(
                "file",
                spec.file_id,
                spec.key,
                name=name,
                max_bytes=MAX_FILE_BYTES,
            )
            if not data:
                raise RuntimeError("downloaded file is empty")
            path = await asyncio.to_thread(
                self._save, "files", data,
                name_hint=name, fallback_ext=".bin",
            )
            return File(name=name, file=str(path))

        raise RuntimeError(f"unsupported media kind: {spec.kind}")

    async def transcribe(self, spec: MediaSpec) -> str:
        return await self.client.transcribe_voice(
            spec.message_id,
            spec.new_id,
            spec.size,
            spec.format_code,
        )


# ------------------------------------------------------------- 组装消息


def _reply_component(
    quote: QuoteInfo,
    media_chain: list[Any] | None = None,
) -> Reply:
    chain: list[Any] = [Plain(quote.text)] if quote.text else []
    if media_chain:
        chain.extend(media_chain)
    return Reply(
        id=quote.message_id,
        chain=chain,
        sender_id=quote.sender_id,
        sender_nickname=quote.sender_name,
        message_str=quote.text,
        text=quote.text,
    )


def _quote_media_with_fallback(quote: QuoteInfo, inbound: GolemInbound) -> QuoteInfo:
    """引用媒体缺少消息身份时回退到当前消息（与 wx-bot downloadAIImage 一致）。"""
    if not quote.media:
        return quote
    current_id, current_new_id = _entry_ints(inbound)
    specs: list[MediaSpec] = []
    for spec in quote.media:
        updates: dict[str, Any] = {}
        # 只有图片/表情会用消息 id 走 Core 的 message 下载接口；语音/视频/
        # 文件若回退到当前消息 id 可能下错媒体，保持原样。转发记录里的
        # 图片没有消息身份（id 是记录条目，不是当前消息），绝不能回退。
        if spec.kind in ("image", "emoji") and not spec.from_record:
            if spec.message_id <= 0 and spec.new_id <= 0:
                if current_id > 0:
                    updates["message_id"] = current_id
                if current_new_id > 0:
                    updates["new_id"] = current_new_id
            if not spec.sender and inbound.sender_id:
                updates["sender"] = inbound.sender_id
            elif (
                inbound.sender_id
                and inbound.sender_id != spec.sender
                and not spec.alt_sender
            ):
                updates["alt_sender"] = inbound.sender_id
        specs.append(replace(spec, **updates) if updates else spec)
    return replace(quote, media=tuple(specs))


async def _materialize_quote_media(
    quote: QuoteInfo,
    media: InboundMediaService,
    *,
    self_id: str,
    download_images: bool,
    download_voice: bool,
    download_video: bool,
    download_files: bool,
) -> tuple[list[Any], str]:
    """下载被引用媒体，返回 (挂在 Reply.chain 里的组件, 抓取状态)。

    状态给下游区分「引用不是图片」（none）和「引用是图片但取图失败」
    （failed / skipped）。失败只降级为引用文本，绝不让整条消息消失。
    """
    if not quote.media:
        return [], "none"
    enabled = {
        "image": download_images,
        "emoji": download_images,
        "voice": download_voice,
        "video": download_video,
        "file": download_files,
    }
    attempted = False
    components: list[Any] = []
    for spec in quote.media:
        if not enabled.get(spec.kind, False):
            continue
        attempted = True
        try:
            component = await media.materialize(
                spec,
                max_bytes=MAX_FORWARD_IMAGE_BYTES if spec.from_record else None,
            )
        except Exception as exc:  # noqa: BLE001 - 引用媒体失败只降级
            logger.warning(
                "wechat_golem(%s): quoted %s download failed: %s",
                self_id,
                spec.kind,
                exc,
            )
            continue
        if component is not None:
            components.append(component)
    if components:
        return components, "fetched"
    return [], ("failed" if attempted else "skipped")


def _record_spec_payload(spec: MediaSpec, *, local_path: str = "") -> dict[str, Any]:
    """把一个图片 ``MediaSpec`` 压成索引里存的小字典（空字段不写）。"""
    payload: dict[str, Any] = {}
    for key in (
        "url",
        "thumb_url",
        "file_id",
        "key",
        "mid_file_id",
        "mid_key",
        "alt_file_id",
        "alt_key",
    ):
        value = str(getattr(spec, key, "") or "").strip()
        if value:
            payload[key] = value
    if local_path:
        payload["local_path"] = local_path
    if spec.size > 0:
        payload["size"] = int(spec.size)
    return payload


def _record_spec_from_payload(payload: Any) -> MediaSpec | None:
    """把索引里的字典还原成图片 ``MediaSpec``；坏数据返回 ``None``。"""
    if not isinstance(payload, Mapping):
        return None

    def field(name: str, limit: int = 1024) -> str:
        value = payload.get(name)
        if not isinstance(value, str):
            return ""
        return value.strip()[:limit]

    url = field("url")
    if url and not _is_http_url(url):
        url = ""
    thumb_url = field("thumb_url")
    if thumb_url and not _is_http_url(thumb_url):
        thumb_url = ""
    file_id = field("file_id")
    key = field("key")
    if not file_id or not key:
        file_id, key = "", ""
    mid_file_id = field("mid_file_id")
    mid_key = field("mid_key")
    if not mid_file_id or not mid_key:
        mid_file_id, mid_key = "", ""
    alt_file_id = field("alt_file_id")
    alt_key = field("alt_key")
    if not alt_file_id or not alt_key:
        alt_file_id, alt_key = "", ""
    if not any((url, thumb_url, file_id, alt_file_id)):
        return None
    return MediaSpec(
        kind="image",
        placeholder=PLACEHOLDERS[IMAGE_MESSAGE_TYPE],
        file_id=file_id,
        key=key,
        mid_file_id=mid_file_id,
        mid_key=mid_key,
        alt_file_id=alt_file_id,
        alt_key=alt_key,
        url=url,
        thumb_url=thumb_url,
        size=_to_int(payload.get("size")),
        local_path=field("local_path", 2048),
        from_record=True,
    )


def _scope_for_inbound(inbound: GolemInbound, platform_id: str) -> str:
    """推导当前入站消息的 ``unified_msg_origin``，口径与 ``golem_mapper`` 一致。"""
    platform = (platform_id or "").strip()
    if not platform:
        return ""
    if inbound.is_group:
        message_type = "GroupMessage"
        session_id = inbound.room_id
    else:
        message_type = "FriendMessage"
        session_id = inbound.sender_id or inbound.receiver_id
    if not session_id:
        return ""
    return f"{platform}:{message_type}:{session_id}"


async def _resolve_quoted_forward_text(
    quote: QuoteInfo,
    inbound: GolemInbound,
    *,
    platform_id: str,
    forward_record_render: bool,
    media: InboundMediaService | None = None,
    forward_record_max_images: int = DEFAULT_FORWARD_RECORD_MAX_IMAGES,
) -> QuoteInfo:
    """引用转发卡片正文缺失时，按引用消息 id 回查适配器自己的转发索引。

    只查本适配器自己的 ``plugin_data/wechat_golem/forward_records`` 有界索引
    （默认 7 天 TTL）：入站时写入渲染文本 + 图片元数据，文本和图片一次拿全。
    不读取任何其它插件目录；索引未命中、损坏或不可用时保留标题并追加明确提示
    （过期用“已过期”，查不到用“无法展开”），不再静默占位。

    微信的引用副本里 ``<recorditem>`` 可能为空，只留下 ``[聊天记录] 标题``；
    命中后替换引用正文，并把图片 Spec 追加进 ``QuoteInfo.media``，随后由
    ``_materialize_quote_media`` 下载后挂到 ``Reply.chain``。未命中/异常时
    原样返回现有占位。
    """
    if not forward_record_render:
        return quote
    # 占位卡片（副本里没有条目）需要回查正文和图片；副本里有条目但没有
    # 图片可下载字段时也回查一次，避免精简副本把 CDN 字段抹掉。
    needs_images = quote.forward_record and not any(
        spec.kind in ("image", "emoji") for spec in quote.media
    )
    if not (quote.forward_placeholder or needs_images):
        return quote
    candidate_ids = quote.lookup_message_ids
    if not candidate_ids and quote.message_id and quote.message_id != "0":
        candidate_ids = (quote.message_id,)
    if not candidate_ids:
        if quote.forward_placeholder:
            return replace(
                quote,
                text=f"{quote.text}{FORWARD_UNAVAILABLE_NOTICE}",
            )
        return quote
    scope = _scope_for_inbound(inbound, platform_id)
    if not scope:
        if quote.forward_placeholder:
            return replace(
                quote,
                text=f"{quote.text}{FORWARD_UNAVAILABLE_NOTICE}",
            )
        return quote

    index_entry: ForwardIndexEntry | None = None
    expired_hit = False
    image_limit = _forward_max_images(forward_record_max_images)
    if media is not None:
        try:
            index_entry, expired_hit = await asyncio.to_thread(
                media.forward_index.lookup_status,
                candidate_ids,
                scope,
            )
        except Exception as exc:  # noqa: BLE001 - 索引坏了按未命中处理
            logger.debug(
                "wechat_golem(%s): forward index lookup failed ids=%s: %s",
                platform_id,
                ",".join(candidate_ids),
                exc,
            )
            index_entry = None
            expired_hit = False
        if index_entry is not None:
            logger.debug(
                "wechat_golem(%s): forward index hit ids=%s scope=%s",
                platform_id,
                ",".join(candidate_ids),
                scope,
            )

    full_text = ""
    if quote.forward_placeholder:
        # 只有占位文本时才需要替换正文；副本里已有条目文本就沿用原文本。
        full_text = (index_entry.text if index_entry is not None else "").strip()
        if not full_text:
            logger.debug(
                "wechat_golem(%s): quoted forward index miss ids=%s scope=%s",
                platform_id,
                ",".join(candidate_ids),
                scope,
            )

    specs: list[MediaSpec] = []
    if index_entry is not None and image_limit > 0:
        for payload in index_entry.images:
            spec = _record_spec_from_payload(payload)
            if spec is not None:
                specs.append(spec)
            if len(specs) >= image_limit:
                break
    new_text = full_text or quote.text
    placeholder_miss = quote.forward_placeholder and not full_text
    if placeholder_miss:
        # 占位且索引没查到正文：给出明确提示，而不是只留模糊的“标题”。
        # 过期条目与从未记录过分开表述，方便用户/模型判断能否恢复。
        notice = FORWARD_EXPIRED_NOTICE if expired_hit else FORWARD_UNAVAILABLE_NOTICE
        new_text = f"{quote.text}{notice}"
    if not full_text and not specs and not placeholder_miss:
        return quote
    if specs:
        logger.debug(
            "wechat_golem(%s): quoted forward record images=%d ids=%s",
            platform_id,
            len(specs),
            ",".join(candidate_ids),
        )
    return replace(
        quote,
        text=new_text,
        media=tuple(quote.media) + tuple(specs),
    )


async def build_rich_message(
    inbound: GolemInbound,
    *,
    self_id: str,
    self_wxid: str = "",
    members: Mapping[str, Any] | None = None,
    media: InboundMediaService,
    voice_transcribe: bool = True,
    download_images: bool = True,
    download_voice: bool = True,
    download_video: bool = True,
    download_files: bool = True,
    forward_record_render: bool = True,
    forward_record_max_items: int = DEFAULT_FORWARD_RECORD_MAX_ITEMS,
    forward_record_max_images: int = DEFAULT_FORWARD_RECORD_MAX_IMAGES,
    group_name: str | None = None,
) -> AstrBotMessage | None:
    """把一条富媒体入站消息组装成 AstrBotMessage；任何单点失败都降级。

    ``download_*`` 为 false 时跳过对应类型的下载，直接使用占位文本。语音
    例外：转写不依赖本地文件，``download_voice=False`` 时仍会尝试转写。
    ``forward_record_render`` 控制 type=19 合并转发记录是否展开成逐行文本；
    ``forward_record_max_images`` 控制记录里最多下载几张图片（0 关闭）。
    """
    image_limit = _forward_max_images(forward_record_max_images)
    forward_images: list[Any] = []
    parsed = parse_rich_inbound(
        inbound,
        self_id=self_id,
        self_wxid=self_wxid,
        members=members,
        forward_record_render=forward_record_render,
        forward_record_max_items=forward_record_max_items,
    )
    if parsed.skip:
        logger.debug(
            "wechat_golem(%s): skip appmsg upload notice (message_id=%s)",
            self_id,
            inbound.message_id,
        )
        return None

    chain: list[Any] = []
    quote_state = "none"
    quote = parsed.quote
    if quote is not None:
        quote = await _resolve_quoted_forward_text(
            quote,
            inbound,
            platform_id=self_id,
            forward_record_render=forward_record_render,
            media=media,
            forward_record_max_images=image_limit,
        )
        effective_quote = _quote_media_with_fallback(quote, inbound)
        quote_components, quote_state = await _materialize_quote_media(
            effective_quote,
            media,
            self_id=self_id,
            download_images=download_images,
            download_voice=download_voice,
            download_video=download_video,
            download_files=download_files,
        )
        chain.append(_reply_component(effective_quote, quote_components))
        quote = effective_quote
    for username, name in parsed.mentions:
        chain.append(At(qq=username, name=name))

    text = (parsed.text or "").strip()
    transcript = ""
    for spec in parsed.media:
        component = None
        if spec.kind in ("image", "emoji") and not download_images:
            chain.append(Plain(spec.placeholder))
            if not text:
                text = spec.placeholder
            continue
        if spec.kind == "video" and not download_video:
            chain.append(Plain(spec.placeholder))
            if not text:
                text = spec.placeholder
            continue
        if spec.kind == "file" and not download_files:
            chain.append(Plain(spec.placeholder))
            if not text:
                text = spec.placeholder
            continue
        if spec.kind == "voice":
            # 语音下载与转写是两个独立开关：转写只依赖 message_id/new_id/
            # size/format，不依赖本地音频，所以下载失败或关闭时仍应尝试。
            if download_voice:
                try:
                    component = await media.materialize(spec)
                except Exception as exc:  # noqa: BLE001
                    logger.debug(
                        "wechat_golem(%s): inbound voice download failed "
                        "(message_id=%s): %s",
                        self_id,
                        inbound.message_id,
                        exc,
                    )
            if component is not None:
                chain.append(component)
            else:
                chain.append(Plain(spec.placeholder))
                if not text:
                    text = spec.placeholder
            if voice_transcribe:
                try:
                    transcript = (await media.transcribe(spec)).strip()
                except Exception as exc:  # noqa: BLE001 - 转写失败不能丢消息
                    logger.warning(
                        "wechat_golem(%s): voice transcribe failed "
                        "(message_id=%s new_id=%s size=%s format=%s): %s",
                        self_id,
                        inbound.message_id,
                        spec.new_id,
                        spec.size,
                        spec.format_code,
                        exc,
                    )
                    transcript = ""
                if transcript:
                    chain.append(Plain(transcript))
            continue
        try:
            component = await media.materialize(spec)
        except Exception as exc:  # noqa: BLE001 - 附件失败只降级，不丢消息
            logger.debug(
                "wechat_golem(%s): inbound %s download failed "
                "(message_id=%s): %s",
                self_id,
                spec.kind,
                inbound.message_id,
                exc,
            )
        if component is None:
            chain.append(Plain(spec.placeholder))
            if not text:
                text = spec.placeholder
            continue
        chain.append(component)

    if transcript:
        text = transcript
    if not text:
        text = parsed.media[0].placeholder if parsed.media else "[消息]"

    # 合并转发记录里的图片：正文里的 `[图片]` 占位保持原位，Image 组件
    # 按记录顺序附在正文之后；下载失败只打 WARNING 并保留占位。
    record_specs = list(parsed.record_images[:image_limit]) if download_images else []
    indexed_specs: list[MediaSpec] = []
    if parsed.record_images and image_limit > 0:
        if len(parsed.record_images) > image_limit:
            logger.warning(
                "wechat_golem(%s): forward record has %d images, "
                "only the first %d are attached (new_id=%s)",
                self_id,
                len(parsed.record_images),
                image_limit,
                inbound.message_id,
            )
        for position, spec in enumerate(record_specs, 1):
            try:
                component = await media.materialize(
                    spec,
                    max_bytes=MAX_FORWARD_IMAGE_BYTES,
                )
            except Exception as exc:  # noqa: BLE001 - 单张失败保留占位
                logger.warning(
                    "wechat_golem(%s): forward record image %d/%d download "
                    "failed (new_id=%s): %s",
                    self_id,
                    position,
                    len(record_specs),
                    inbound.message_id,
                    exc,
                )
                indexed_specs.append(spec)
                continue
            if not isinstance(component, Image):
                logger.warning(
                    "wechat_golem(%s): forward record image %d/%d unavailable "
                    "(new_id=%s)",
                    self_id,
                    position,
                    len(record_specs),
                    inbound.message_id,
                )
                indexed_specs.append(spec)
                continue
            forward_images.append(component)
            try:
                local_path = str(component.path or "")
            except Exception:  # noqa: BLE001 - 记忆路径失败不影响本次投递
                local_path = ""
            indexed_specs.append(
                replace(spec, local_path=local_path) if local_path else spec
            )

    # 入站时把文本 + 图片元数据写进适配器自己的转发索引；引用场景按
    # svrid/newid 回查，不读取其它插件目录，也不受内存缓存影响。
    # 纯文本记录、关闭图片下载或 forward_record_max_images=0 时也要写文本索引，
    # 这样引用回查不依赖图片下载也能补全正文。
    # 即使图片全部下载失败也照写：引用时可以再试一次 CDN。
    if parsed.is_forward_record and forward_record_render:
        scope = _scope_for_inbound(inbound, self_id)
        if scope:
            try:
                await asyncio.to_thread(
                    media.forward_index.record,
                    scope,
                    [inbound.new_id, inbound.core_id],
                    text=text,
                    images=[
                        _record_spec_payload(spec, local_path=spec.local_path)
                        for spec in indexed_specs
                    ],
                )
            except Exception as exc:  # noqa: BLE001 - 索引失败不影响入站
                logger.debug(
                    "wechat_golem(%s): forward index record failed: %s",
                    self_id,
                    exc,
                )

    if not chain:
        chain = [Plain(text)]
    elif forward_images and not any(isinstance(item, Plain) for item in chain):
        # 只有 @ 组件时也必须把正文放进链里，否则模型看不到记录文本。
        chain.append(Plain(text))
    chain.extend(forward_images)

    message = build_astrbot_message(
        replace(
            inbound,
            message_type=TEXT_MESSAGE_TYPE,
            content=text,
        ),
        self_id=self_id,
        group_name=group_name,
    )
    if message is None:
        return None
    message.message = chain
    message.message_str = text
    if quote is not None:
        message.is_reply = True
        message.ref_msg = {"text": quote.text}
        message.reply_kind = "quote"
        message.quoted_text = quote.text
        message.reply_to = {
            "matched": True,
            "strategy": "direct-ref-msg",
            "matched_message_id": quote.message_id,
        }
        # 给下游（史官等）判断「引用的是什么」以及取图是否成功；不依赖
        # Reply 组件额外的私有字段，AstrBotMessage 允许附加属性。
        message.quoted_media_kind = quote.media_kind
        message.quoted_media_state = quote_state
        message.quoted_media_type = quote.quoted_type
        # refermsg 的 svrid/newid/new_id 都是候选消息 ID；归档记录按原消息
        # 的 message_id 落盘，下游（史官等）需要逐个尝试而不是只看 Reply.id。
        candidate_ids = list(quote.lookup_message_ids)
        if (
            quote.message_id
            and quote.message_id != "0"
            and quote.message_id not in candidate_ids
        ):
            candidate_ids.insert(0, quote.message_id)
        message.quoted_message_ids = candidate_ids
        # 引用合并转发时把解析结果标在事件消息上，供 on_llm_request 兜底
        # 注入（即使 AstrBot 核心或旧版运行时不提取 Reply 也能看到）。
        message.quoted_forward = bool(
            quote.forward_record or quote.forward_placeholder
        )
        message.quoted_forward_text = quote.text if message.quoted_forward else ""
        message.quoted_forward_sender_name = (
            quote.sender_name if message.quoted_forward else ""
        )
    return message
