"""Golem 入站富媒体与引用解析。

职责分三层：

* ``parse_rich_inbound``：纯解析。把 type=3/34/43/47/49 的 XML 归一化
  成 ``MediaSpec`` / ``QuoteInfo`` / @ 成员，不做任何网络请求，方便单测。
* ``InboundMediaService``：下载与落盘。所有失败都抛异常，由上层降级成
  占位文本，绝不让一条消息因为附件而消失。
* ``build_rich_message``：把解析结果和下载结果组装成 AstrBotMessage。

报文里的 XML 来自不可信输入：解析时删除非法控制字符，属性提取只接受
明确的名字，外部 URL 只允许公网 http(s)，且下载时不携带 Core 的 token。

磁盘占用按“总量 + 保留时长”双阈值清理：每次落盘后检查一次，超过总大小
或超过 TTL 的文件按 mtime 从旧到新删除；只扫描插件自己的 inbound 目录。
"""

from __future__ import annotations

import html
import ipaddress
import re
import time
import uuid
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from astrbot import logger
from astrbot.api.message_components import At, File, Image, Plain, Record, Reply, Video
from astrbot.api.platform import AstrBotMessage
from astrbot.core.utils.astrbot_path import get_astrbot_plugin_data_path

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

_SENDER_PREFIX = re.compile(r"^[^\n:]{1,128}:\s*\r?\n")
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
    alt_file_id: str = ""
    alt_key: str = ""
    url: str = ""
    size: int = 0
    name: str = ""
    ext: str = ""
    message_id: int = 0
    new_id: int = 0
    sender: str = ""
    duration_ms: int = 0
    format_code: int = 0


@dataclass(frozen=True)
class QuoteInfo:
    message_id: str
    sender_id: str
    sender_name: str
    text: str


@dataclass
class ParsedInbound:
    text: str
    media: list[MediaSpec] = field(default_factory=list)
    quote: QuoteInfo | None = None
    mentions: list[tuple[str, str]] = field(default_factory=list)
    skip: bool = False
    """整条消息都应被丢弃（例如 appmsg type=74 的文件上传通知）。"""


# ------------------------------------------------------------------ 解析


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


def _parse_image(inbound: GolemInbound, content: str) -> ParsedInbound:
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
    file_id = _first_cdn_id(big, mid, thumb)
    alt_file_id = _first_cdn_id(thumb)
    alt_key = thumb_key
    if file_id and file_id == alt_file_id and not key:
        key = alt_key
    url = _first_http_url(big, mid, thumb)
    size = _to_int(
        attr("cdnbigimgsize") or attr("length") or attr("cdnthumblength")
    )
    message_id, new_id = _entry_ints(inbound)
    spec = MediaSpec(
        kind="image",
        placeholder=PLACEHOLDERS[IMAGE_MESSAGE_TYPE],
        file_id=file_id,
        key=key,
        alt_file_id=alt_file_id if alt_file_id != file_id else "",
        alt_key=alt_key if alt_file_id != file_id else "",
        url=url,
        size=size,
        message_id=message_id,
        new_id=new_id,
        sender=inbound.sender_id or attr("fromusername"),
    )
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _parse_voice(inbound: GolemInbound, content: str) -> ParsedInbound:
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
    placeholder = "[语音（已取消）]" if cancelled else PLACEHOLDERS[VOICE_MESSAGE_TYPE]
    if cancelled or length <= 0:
        return ParsedInbound(text=placeholder, media=[])
    message_id, new_id = _entry_ints(inbound)
    spec = MediaSpec(
        kind="voice",
        placeholder=placeholder,
        size=length,
        message_id=message_id,
        new_id=new_id,
        sender=inbound.sender_id,
        duration_ms=duration_ms,
        format_code=format_code,
    )
    return ParsedInbound(text=placeholder, media=[spec])


def _parse_video(inbound: GolemInbound, content: str) -> ParsedInbound:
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
    spec = MediaSpec(
        kind="video",
        placeholder=PLACEHOLDERS[VIDEO_MESSAGE_TYPE],
        file_id=_first_cdn_id(url),
        key=key,
        size=size,
        duration_ms=duration_ms,
        sender=inbound.sender_id,
    )
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _parse_emoji(inbound: GolemInbound, content: str) -> ParsedInbound:
    root = parse_xml(content)
    element = find_element(root, "emoji")
    if element is None:
        element = root if root is not None and _local_name(root.tag) == "emoji" else None

    def attr(name: str) -> str:
        return _attr(element, content, name)

    url = _first_http_url(attr("cdnurl"), attr("encrypturl"), attr("thumburl"))
    size = _to_int(attr("len") or attr("androidlen"))
    spec = MediaSpec(
        kind="emoji",
        placeholder=PLACEHOLDERS[EMOJI_MESSAGE_TYPE],
        url=url,
        size=size,
        sender=inbound.sender_id or attr("fromusername"),
    )
    return ParsedInbound(text=spec.placeholder, media=[spec])


def _describe_quoted(quoted_type: str, content: str) -> str:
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
        return _describe_appmsg_body(app)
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


def _parse_quote(
    root: ET.Element | None,
    *,
    self_id: str,
    self_wxid: str,
    members: Mapping[str, Any] | None,
) -> QuoteInfo | None:
    refer = find_element(root, "refermsg")
    if refer is None:
        return None
    quoted_type = _direct_text(refer, "type")
    message_id = (
        _direct_text(refer, "svrid")
        or _direct_text(refer, "newid")
        or _direct_text(refer, "new_id")
    )
    from_user = _direct_text(refer, "fromusr") or _direct_text(refer, "fromuser")
    chat_user = _direct_text(refer, "chatusr") or _direct_text(refer, "chatuser")
    display_name = _direct_text(refer, "displayname")
    content = _node_inner_xml(_direct_child(refer, "content"))
    text = _describe_quoted(quoted_type, content)

    sender = chat_user or from_user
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
    )


def _describe_appmsg_body(app: ET.Element) -> str:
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
    if subtype == 19:
        return _prefixed("[聊天记录]", title)
    if subtype in (2000, 2001):
        label = "[转账]" if subtype == 2000 else "[红包]"
        return _prefixed(label, title or des)
    label = "[应用消息]" if subtype == 0 else f"[应用消息 type={subtype}]"
    return _prefixed(label, title or des)


def _parse_appmsg(
    inbound: GolemInbound,
    content: str,
    *,
    self_id: str,
    self_wxid: str,
    members: Mapping[str, Any] | None,
) -> ParsedInbound:
    root = parse_xml(content)
    app = find_element(root, "appmsg")
    if app is None and root is not None and _local_name(root.tag) == "appmsg":
        app = root
    quote = _parse_quote(
        root,
        self_id=self_id,
        self_wxid=self_wxid,
        members=members,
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

    if app is not None:
        text = _describe_appmsg_body(app)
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
    ) -> None:
        self.client = client
        self.adapter_id = adapter_id
        self.root = Path(root) if root else Path(
            get_astrbot_plugin_data_path()
        ) / "wechat_golem" / "inbound"
        self.cache_max_bytes = max(1, int(cache_max_bytes))
        self.cache_ttl_s = max(0, int(cache_ttl_s))
        self._last_prune = 0.0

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
        try:
            # 落盘后立即检查，保证目录不会长期超过 media_cache_mb。
            self.prune(force=True)
        except Exception as exc:  # noqa: BLE001 - 清理失败不影响消息投递
            logger.debug("wechat_golem: media prune failed: %s", exc)
        return target

    def prune(self, *, force: bool = False) -> None:
        """按总量和 TTL 清理旧文件；每 60 秒最多执行一次。"""
        now_monotonic = time.monotonic()
        if not force and now_monotonic - self._last_prune < PRUNE_INTERVAL_S:
            return
        self._last_prune = now_monotonic
        if not self.root.exists():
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

        if total <= self.cache_max_bytes:
            return
        for _, size, path in sorted(files, key=lambda item: item[0]):
            if total <= self.cache_max_bytes:
                break
            try:
                path.unlink()
                total -= size
            except OSError:
                continue

    async def _download_image(self, spec: MediaSpec) -> tuple[bytes, str]:
        errors: list[str] = []
        pairs = [(spec.file_id, spec.key)]
        if spec.alt_file_id:
            pairs.append((spec.alt_file_id, spec.alt_key))
        for file_id, key in pairs:
            if not file_id or not key:
                continue
            try:
                return await self.client.download_cdn_media(
                    "image",
                    file_id,
                    key,
                    max_bytes=MAX_IMAGE_BYTES,
                )
            except Exception as exc:  # noqa: BLE001 - 继续尝试下一种来源
                errors.append(str(exc))
        if spec.url and _is_public_http_url(spec.url):
            try:
                return await self.client.download_external(
                    spec.url,
                    max_bytes=MAX_IMAGE_BYTES,
                )
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        if spec.message_id or spec.new_id:
            try:
                data, content_type = await self.client.download_message_image(
                    spec.message_id,
                    spec.new_id,
                    spec.sender,
                    spec.size,
                    max_bytes=MAX_IMAGE_BYTES,
                )
                return data, content_type
            except Exception as exc:  # noqa: BLE001
                errors.append(str(exc))
        raise RuntimeError(
            "image download failed: " + ("; ".join(errors) or "no source")
        )

    async def materialize(self, spec: MediaSpec) -> Any | None:
        """下载一个附件并返回 AstrBot 组件；失败抛异常由上层降级。"""
        if spec.kind == "image":
            data, content_type = await self._download_image(spec)
            if not data or not _looks_like_image(data, content_type):
                raise RuntimeError("downloaded image is empty or not an image")
            ext = _image_extension(data, content_type)
            path = self._save("images", data, name_hint=f"image{ext}", fallback_ext=ext)
            return Image.fromFileSystem(str(path))

        if spec.kind == "emoji":
            if not spec.url or not _is_public_http_url(spec.url):
                raise RuntimeError("emoji has no public download URL")
            data, content_type = await self.client.download_external(
                spec.url,
                max_bytes=MAX_EMOJI_BYTES,
            )
            if not data or not _looks_like_image(data, content_type):
                raise RuntimeError("downloaded emoji is empty or not an image")
            ext = _image_extension(data, content_type)
            path = self._save("emojis", data, name_hint=f"emoji{ext}", fallback_ext=ext)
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
            path = self._save("voices", data, name_hint=f"voice{ext}", fallback_ext=ext)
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
            path = self._save(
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
            path = self._save("files", data, name_hint=name, fallback_ext=".bin")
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


def _reply_component(quote: QuoteInfo) -> Reply:
    chain = [Plain(quote.text)] if quote.text else []
    return Reply(
        id=quote.message_id,
        chain=chain,
        sender_id=quote.sender_id,
        sender_nickname=quote.sender_name,
        message_str=quote.text,
        text=quote.text,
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
    group_name: str | None = None,
) -> AstrBotMessage | None:
    """把一条富媒体入站消息组装成 AstrBotMessage；任何单点失败都降级。

    ``download_*`` 为 false 时跳过对应类型的下载，直接使用占位文本。语音
    例外：转写不依赖本地文件，``download_voice=False`` 时仍会尝试转写。
    """
    parsed = parse_rich_inbound(
        inbound,
        self_id=self_id,
        self_wxid=self_wxid,
        members=members,
    )
    if parsed.skip:
        logger.debug(
            "wechat_golem(%s): skip appmsg upload notice (message_id=%s)",
            self_id,
            inbound.message_id,
        )
        return None

    chain: list[Any] = []
    if parsed.quote is not None:
        chain.append(_reply_component(parsed.quote))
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
    if not chain:
        chain = [Plain(text)]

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
    if parsed.quote is not None:
        message.is_reply = True
        message.ref_msg = {"text": parsed.quote.text}
        message.reply_kind = "quote"
        message.quoted_text = parsed.quote.text
        message.reply_to = {
            "matched": True,
            "strategy": "direct-ref-msg",
            "matched_message_id": parsed.quote.message_id,
        }
    return message
