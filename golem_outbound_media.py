"""AstrBot MessageChain -> Golem 发送接口的出站拆分与执行。

本模块只负责“怎么发”，不碰入站解析。调用方（``GolemPlatformAdapter``）
把消息链和会话信息交进来，这里按固定顺序拆成若干发送段：

1. ``Reply`` 最前：``POST /api/message/quote``，正文是链里合并后的文字。
2. 其余组件按链顺序处理，图片/语音/视频/文件逐条发送；
3. 所有 ``Plain``（以及群聊 ``At`` 拼出的 "@昵称"）合并成一条文本，
   放在链里第一个文字组件的位置；没有文字就不发文本段。

媒体来源支持本地路径、``file://``、``base64://``、``data:`` 和 http(s)
URL。URL 直接交给 Core 下载；其余形式读出字节后用 multipart 的 ``file``
字段上传——这是 Core 文档与 relaybot Go 适配器使用的发送方式
（``/api/cdn/upload/*`` 返回的是 file_id/aes_key，不是可回传的 URL）。

失败语义：单段失败只记录并继续后面的段，不重发已经成功的内容；
``GolemOutcomeUnknownError`` 绝不重试。全部段都失败时把第一个异常抛给
上层；只要有一段成功就只记日志，避免上层重试导致重复发送。
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import mimetypes
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from astrbot import logger
from astrbot.api.message_components import (
    At,
    File,
    Image,
    Plain,
    Record,
    Reply,
    Video,
)

from .golem_client import (
    GolemAPIError,
    GolemClient,
    GolemNotLoggedInError,
    GolemOutcomeUnknownError,
    GolemReceipt,
    MultipartFile,
)

IMAGE_MAX_BYTES = 20 * 1024 * 1024
"""图片上限（relaybot Go 适配器同样限制 20MiB）。"""

MEDIA_MAX_BYTES = 25 * 1024 * 1024
"""语音/视频/文件上限；超过这个尺寸 Core 会走 MPMC 或返回 413。"""

MEDIA_SEND_TIMEOUT = 60.0
"""上传媒体时的请求超时（秒），比文本的 15s 宽裕。"""

VOICE_FORMAT_AMR = 0
VOICE_FORMAT_SPEEX = 1
VOICE_FORMAT_MP3 = 2
VOICE_FORMAT_WAVE = 3
VOICE_FORMAT_SILK = 4

_VOICE_EXT_FORMATS = {
    ".mp3": VOICE_FORMAT_MP3,
    ".amr": VOICE_FORMAT_AMR,
    ".spx": VOICE_FORMAT_SPEEX,
    ".speex": VOICE_FORMAT_SPEEX,
    ".wav": VOICE_FORMAT_WAVE,
    ".wave": VOICE_FORMAT_WAVE,
    ".silk": VOICE_FORMAT_SILK,
}

_DEFAULT_NAMES = {
    "image": "image.png",
    "voice": "voice.mp3",
    "video": "video.mp4",
    "file": "file",
}

_REFER_ID_KINDS = ("image", "video")
"""无文字引用时可将 refer_id 挂到图片/视频上。

golem-core 1.0.4 起 /api/message/quote 要求完整 refer 对象；图片/视频
（multipart 上传）接口目前只传 refer_id：未确认 Core 是否在
/api/message/image 与 /api/message/video 上同样校验 refer 对象。若确认
需要，应在 ``_send_image`` / ``_send_video`` 里以 Core 约定的字段补上
``segment.refer``（plan_outbound 目前只给媒体段填 refer_id）。
"""


class OutboundMediaError(Exception):
    """出站媒体无法读取/编码；只影响当前段。"""


@dataclass(frozen=True)
class MediaRef:
    """一个待解析的媒体来源。"""

    source: str = ""
    path_hint: str = ""
    name: str = ""
    alternates: tuple[str, ...] = ()


@dataclass(frozen=True)
class OutboundSegment:
    """消息链拆分后的一次发送。"""

    kind: str
    """``quote`` / ``text`` / ``image`` / ``voice`` / ``video`` / ``file``。"""

    text: str = ""
    mentions: tuple[str, ...] = ()
    media: MediaRef | None = None
    thumb: MediaRef | None = None
    refer_id: int = 0
    refer: dict[str, Any] | None = None
    """golem-core 1.0.4 起引用接口要求的完整 refer 对象（可选）。"""
    name: str = ""


@dataclass
class OutboundPlan:
    segments: list[OutboundSegment] = field(default_factory=list)
    unsupported: list[str] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.segments


@dataclass(frozen=True)
class ResolvedMedia:
    kind: str
    """``url`` 或 ``file``。"""

    url: str = ""
    data: bytes = b""
    filename: str = ""
    content_type: str = "application/octet-stream"


@dataclass
class OutboundResult:
    sent: int = 0
    failed: int = 0
    errors: list[BaseException] = field(default_factory=list)


# ---------------------------------------------------------------- 拆分消息链


def _alternates(primary: str, *candidates: str) -> tuple[str, ...]:
    """构造候选来源列表，去掉空值和与主来源重复的项。"""
    result: list[str] = []
    for candidate in candidates:
        text = (candidate or "").strip()
        if text and text != primary and text not in result:
            result.append(text)
    return tuple(result)


def _reply_refer_id(component: Reply) -> int:
    raw = str(getattr(component, "id", "") or "").strip()
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def _is_platform_self(target: str, self_id: str) -> bool:
    """判断出站目标是不是平台实例 ID（入站 At 归一化后的值）。"""
    platform_id = (self_id or "").strip()
    return bool(platform_id) and target.strip().casefold() == platform_id.casefold()


def plan_outbound(
    chain: Sequence[Any],
    *,
    is_group: bool,
    self_id: str = "",
    self_wxid: str = "",
    refer_lookup: Callable[[int], dict[str, Any] | None] | None = None,
) -> OutboundPlan:
    """把消息链拆成确定顺序的发送段。

    文字（含群聊 ``At`` 的 "@昵称"）先收集，最后合并到链里第一个文字
    组件的位置。私聊里的 ``At`` 直接忽略；``AtAll`` 不拼名字，记入
    unsupported。

    入站“@机器人”的 ``At.qq`` 会被归一化成平台实例 ID；原样转发时
    这里把 ``qq == self_id`` 映射回登录的微信 wxid，保持 @ 机器人自己
    的语义。拿不到 wxid 时丢弃这个 At，避免把平台 ID 发给 Core。
    """
    items: list[OutboundSegment | None] = []
    text_parts: list[str] = []
    mentions: list[str] = []
    unsupported: list[str] = []
    text_slot: int | None = None
    quote_id = 0
    quote_seen = False

    def mark_text_slot() -> None:
        nonlocal text_slot
        if text_slot is None:
            text_slot = len(items)
            items.append(None)

    for component in chain:
        if isinstance(component, Plain):
            mark_text_slot()
            text_parts.append(component.text or "")
            continue

        if isinstance(component, Reply):
            if quote_seen:
                unsupported.append("Reply")
                continue
            quote_seen = True
            quote_id = _reply_refer_id(component)
            if quote_id <= 0:
                unsupported.append("Reply:bad-id")
            continue

        if isinstance(component, At):
            if not is_group:
                # 私聊没有 @ 语义，直接忽略。
                continue
            target = str(component.qq)
            if target == "all":
                unsupported.append(type(component).__name__ + ":all")
                continue
            if _is_platform_self(target, self_id):
                if self_wxid.strip():
                    target = self_wxid.strip()
                else:
                    logger.debug(
                        "wechat_golem: drop outbound At for platform self_id=%s "
                        "because the login wxid is unknown.",
                        self_id,
                    )
                    unsupported.append("At:self-id-without-wxid")
                    continue
            if target and target not in mentions:
                mentions.append(target)
            name = (component.name or "").strip()
            if name:
                mark_text_slot()
                text_parts.append(f"@{name} ")
            continue

        if isinstance(component, Image):
            items.append(
                OutboundSegment(
                    kind="image",
                    media=MediaRef(
                        source=component.url or component.file or "",
                        path_hint=component.path or "",
                        alternates=_alternates(
                            component.url or component.file or "",
                            component.file or "",
                        ),
                    ),
                )
            )
            continue

        if isinstance(component, Record):
            items.append(
                OutboundSegment(
                    kind="voice",
                    media=MediaRef(
                        source=(
                            component.file
                            or component.url
                            or component.path
                            or ""
                        ),
                        path_hint=component.path or "",
                        alternates=_alternates(
                            component.file
                            or component.url
                            or component.path
                            or "",
                            component.url or "",
                            component.path or "",
                        ),
                    ),
                )
            )
            continue

        if isinstance(component, Video):
            items.append(
                OutboundSegment(
                    kind="video",
                    media=MediaRef(
                        source=component.file or component.url or "",
                        path_hint=component.path or "",
                        alternates=_alternates(
                            component.file or component.url or "",
                            component.url or "",
                        ),
                    ),
                    thumb=(
                        MediaRef(source=component.cover)
                        if component.cover
                        else None
                    ),
                )
            )
            continue

        if isinstance(component, File):
            items.append(
                OutboundSegment(
                    kind="file",
                    media=MediaRef(
                        source=component.file_ or component.url or "",
                        name=component.name or "",
                        alternates=_alternates(
                            component.file_ or component.url or "",
                            component.url or "",
                        ),
                    ),
                    name=component.name or "",
                )
            )
            continue

        unsupported.append(type(component).__name__)

    text = "".join(text_parts)
    media_items = [item for item in items if item is not None]

    quote_segment: OutboundSegment | None = None
    if quote_id > 0:
        if text.strip():
            # 引用接口只接受文本，合并后的文字随引用一起发。
            quote_segment = OutboundSegment(
                kind="quote",
                text=text,
                mentions=tuple(mentions),
                refer_id=quote_id,
                refer=refer_lookup(quote_id) if refer_lookup else None,
            )
            text = ""
        else:
            # 没有文字可引用时，把 refer_id 挂到第一条支持它的媒体上。
            attached = False
            rebuilt: list[OutboundSegment] = []
            for item in media_items:
                if not attached and item.kind in _REFER_ID_KINDS:
                    item = replace(item, refer_id=quote_id)
                    attached = True
                rebuilt.append(item)
            media_items = rebuilt
            if not attached:
                unsupported.append("Reply:no-content")

    segments: list[OutboundSegment] = []
    if quote_segment is not None:
        segments.append(quote_segment)

    if text.strip():
        for item in items:
            if item is None:
                segments.append(
                    OutboundSegment(
                        kind="text",
                        text=text,
                        mentions=tuple(mentions),
                    )
                )
            else:
                segments.append(item)
    else:
        segments.extend(media_items)

    return OutboundPlan(segments=segments, unsupported=unsupported)


# -------------------------------------------------------------- 媒体来源解析


def _filename_from_url(url: str) -> str:
    return Path(unquote(urlparse(url).path or "")).name


def _default_content_type(kind: str, filename: str) -> str:
    guessed = mimetypes.guess_type(filename)[0]
    if guessed:
        return guessed
    if kind == "image":
        return "image/png"
    if kind == "voice":
        return "audio/mpeg"
    if kind == "video":
        return "video/mp4"
    return "application/octet-stream"


def _decode_base64(payload: str, *, label: str) -> bytes:
    cleaned = "".join(payload.split())
    padding = (-len(cleaned)) % 4
    try:
        return base64.b64decode(cleaned + "=" * padding, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise OutboundMediaError(f"invalid base64 {label}: {exc}") from exc


def _decode_data_uri(uri: str) -> tuple[bytes, str]:
    header, _, payload = uri[5:].partition(",")
    if not _:
        raise OutboundMediaError("invalid data: URI, missing ','")
    content_type = header.split(";", 1)[0].strip() or "application/octet-stream"
    if ";base64" in header.lower():
        data = _decode_base64(payload, label="data: URI")
    else:
        data = unquote(payload).encode("utf-8")
    return data, content_type


def _file_uri_to_path(uri: str) -> str:
    parsed = urlparse(uri)
    path = url2pathname(unquote(parsed.path))
    if parsed.netloc:
        path = f"//{parsed.netloc}{path}"
    return path


def _read_file(path: Path, *, max_bytes: int, kind: str) -> bytes:
    try:
        size = path.stat().st_size
    except OSError as exc:
        raise OutboundMediaError(f"cannot stat {kind} file {path}: {exc}") from exc
    if size > max_bytes:
        raise OutboundMediaError(
            f"{kind} file is too large: {size} bytes > {max_bytes} bytes; "
            "use an http(s) URL so Core can fetch it directly"
        )
    try:
        return path.read_bytes()
    except OSError as exc:
        raise OutboundMediaError(f"cannot read {kind} file {path}: {exc}") from exc


def _resolve_candidate(
    candidate: str,
    *,
    ref: MediaRef,
    kind: str,
    default_name: str,
    max_bytes: int,
) -> ResolvedMedia | None:
    text = (candidate or "").strip()
    if not text:
        return None

    lower = text.lower()
    if lower.startswith(("http://", "https://")):
        filename = ref.name or _filename_from_url(text) or default_name
        return ResolvedMedia(
            kind="url",
            url=text,
            filename=filename,
            content_type=_default_content_type(kind, filename),
        )

    data: bytes | None = None
    content_type = ""
    filename = ref.name

    if lower.startswith("base64://"):
        encoded = text[len("base64://") :]
        if len(encoded) > max_bytes * 4 // 3 + 16:
            raise OutboundMediaError(
                f"{kind} base64 payload is too large (> {max_bytes} bytes decoded)"
            )
        data = _decode_base64(encoded, label=f"{kind} media")
        filename = filename or default_name
    elif lower.startswith("data:"):
        data, content_type = _decode_data_uri(text)
        filename = filename or default_name
    else:
        path_text = _file_uri_to_path(text) if lower.startswith("file://") else text
        path = Path(path_text).expanduser()
        if not path.is_file():
            return None
        data = _read_file(path, max_bytes=max_bytes, kind=kind)
        filename = filename or path.name or default_name

    if len(data) > max_bytes:
        raise OutboundMediaError(
            f"{kind} data is too large: {len(data)} bytes > {max_bytes} bytes"
        )
    filename = filename or default_name
    return ResolvedMedia(
        kind="file",
        data=data,
        filename=filename,
        content_type=content_type or _default_content_type(kind, filename),
    )


def resolve_media(
    ref: MediaRef,
    *,
    kind: str,
    max_bytes: int,
) -> ResolvedMedia:
    """把 MediaRef 解析成 URL 或内存中的文件字节。"""
    default_name = _DEFAULT_NAMES.get(kind, "file")
    for candidate in (ref.source, ref.path_hint, *ref.alternates):
        resolved = _resolve_candidate(
            candidate,
            ref=ref,
            kind=kind,
            default_name=default_name,
            max_bytes=max_bytes,
        )
        if resolved is not None:
            return resolved
    raise OutboundMediaError(
        f"cannot resolve {kind} media: source={ref.source!r} "
        f"path_hint={ref.path_hint!r}"
    )


# ---------------------------------------------------------------- 语音参数


def _is_mp3_frame_header(data: bytes) -> bool:
    """只认 Layer III 的合法帧头，避免把 AAC ADTS（0xFFF1）当成 MP3。"""
    if len(data) < 4:
        return False
    header = int.from_bytes(data[:4], "big")
    if (header & 0xFFE00000) != 0xFFE00000:
        return False
    version = (header >> 19) & 0x3
    layer = (header >> 17) & 0x3
    bitrate_index = (header >> 12) & 0xF
    rate_index = (header >> 10) & 0x3
    return (
        version != 1
        and layer == 1
        and bitrate_index not in (0, 15)
        and rate_index != 3
    )


def sniff_voice_format(data: bytes) -> int | None:
    if data.startswith(b"#!AMR"):
        return VOICE_FORMAT_AMR
    if b"#!SILK" in data[:16]:
        return VOICE_FORMAT_SILK
    if data.startswith(b"Speex   "):
        return VOICE_FORMAT_SPEEX
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WAVE":
        return VOICE_FORMAT_WAVE
    if data.startswith(b"ID3") or _is_mp3_frame_header(data):
        return VOICE_FORMAT_MP3
    return None


def voice_format_from_name(filename: str) -> int | None:
    return _VOICE_EXT_FORMATS.get(Path(filename).suffix.lower())


_MP3_BITRATES_MPEG1_L3 = (
    0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0,
)
_MP3_BITRATES_MPEG2_L3 = (
    0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0,
)
_MP3_SAMPLE_RATES = {
    3: (44100, 48000, 32000),  # MPEG 1
    2: (22050, 24000, 16000),  # MPEG 2
    0: (11025, 12000, 8000),   # MPEG 2.5
}


def _mp3_duration_ms(data: bytes) -> int:
    offset = 0
    if data[:3] == b"ID3" and len(data) >= 10:
        size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        offset = 10 + size + (10 if data[5] & 0x10 else 0)

    pos = offset
    total_ms = 0.0
    frames = 0
    while pos + 4 <= len(data):
        header = int.from_bytes(data[pos : pos + 4], "big")
        if (header & 0xFFE00000) != 0xFFE00000:
            pos += 1
            continue
        version = (header >> 19) & 0x3
        layer = (header >> 17) & 0x3
        bitrate_index = (header >> 12) & 0xF
        rate_index = (header >> 10) & 0x3
        padding = (header >> 9) & 0x1
        if (
            version == 1
            or layer != 1  # Layer III
            or bitrate_index in (0, 15)
            or rate_index == 3
        ):
            pos += 1
            continue
        table = (
            _MP3_BITRATES_MPEG1_L3
            if version == 3
            else _MP3_BITRATES_MPEG2_L3
        )
        bitrate = table[bitrate_index] * 1000
        sample_rate = _MP3_SAMPLE_RATES[version][rate_index]
        samples = 1152 if version == 3 else 576
        frame_len = (samples // 8) * bitrate // sample_rate + padding
        if frame_len < 4:
            pos += 1
            continue
        total_ms += samples * 1000.0 / sample_rate
        frames += 1
        pos += frame_len

    return int(round(total_ms)) if frames else 0


_AMR_FRAME_BYTES = (13, 14, 16, 18, 20, 21, 27, 32, 6, 0, 0, 0, 0, 0, 0, 1)


def _amr_duration_ms(data: bytes) -> int:
    if data.startswith(b"#!AMR-WB\n"):
        header = 9
    elif data.startswith(b"#!AMR\n"):
        header = 6
    else:
        return 0
    pos = header
    frames = 0
    while pos < len(data):
        mode = data[pos] >> 3
        if mode == 15:
            break
        size = _AMR_FRAME_BYTES[mode]
        if size <= 0:
            break
        frames += 1
        pos += size
    return frames * 20


def _wav_duration_ms(data: bytes) -> int:
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return 0
    pos = 12
    byte_rate = 0
    data_size = 0
    while pos + 8 <= len(data):
        chunk_id = data[pos : pos + 4]
        size = int.from_bytes(data[pos + 4 : pos + 8], "little")
        body = pos + 8
        if chunk_id == b"fmt " and size >= 16 and body + 12 <= len(data):
            byte_rate = int.from_bytes(data[body + 8 : body + 12], "little")
        elif chunk_id == b"data":
            data_size = min(size, max(0, len(data) - body))
            break
        pos = body + size + (size & 1)
    if byte_rate > 0 and data_size > 0:
        return int(data_size * 1000 / byte_rate)
    return 0


def estimate_voice_duration_ms(data: bytes, voice_format: int) -> int:
    """估算语音时长（毫秒）。估不出来时回落到 1 秒，只影响气泡长度。"""
    if voice_format == VOICE_FORMAT_MP3:
        duration = _mp3_duration_ms(data)
    elif voice_format == VOICE_FORMAT_AMR:
        duration = _amr_duration_ms(data)
    elif voice_format == VOICE_FORMAT_WAVE:
        duration = _wav_duration_ms(data)
    else:
        duration = 0
    return duration if duration > 0 else 1000


def _voice_params(media: ResolvedMedia) -> tuple[int, int]:
    voice_format = sniff_voice_format(media.data) if media.data else None
    if voice_format is None:
        voice_format = voice_format_from_name(media.filename)
    if voice_format is None:
        label = media.filename or media.url or "media"
        raise OutboundMediaError(
            f"unsupported voice format for {label}; "
            "convert it to MP3/AMR/SILK/WAVE/SPEEX first"
        )
    duration = (
        estimate_voice_duration_ms(media.data, voice_format)
        if media.data
        else 1000
    )
    return voice_format, duration


# -------------------------------------------------------------------- 发送


def _as_fields(**values: Any) -> dict[str, str]:
    return {
        key: str(value)
        for key, value in values.items()
        if value is not None and str(value) != ""
    }


async def _send_image(
    client: GolemClient,
    receiver: str,
    segment: OutboundSegment,
) -> GolemReceipt:
    media = await asyncio.to_thread(
        resolve_media,
        segment.media or MediaRef(),
        kind="image",
        max_bytes=IMAGE_MAX_BYTES,
    )
    # 引用媒体目前只带 refer_id（见 _REFER_ID_KINDS 注释：Core 1.0.4 是否在
    # 图片/视频接口校验 refer 对象尚未确认）。
    fields = _as_fields(receiver=receiver, refer_id=segment.refer_id or None)
    if media.kind == "url":
        fields["url"] = media.url
        files: list[MultipartFile] = []
    else:
        files = [
            MultipartFile(
                field="file",
                filename=media.filename,
                data=media.data,
                content_type=media.content_type,
            )
        ]
    return await client.send_multipart(
        "/api/message/image",
        fields=fields,
        files=files,
        timeout=MEDIA_SEND_TIMEOUT,
    )


async def _send_voice(
    client: GolemClient,
    receiver: str,
    segment: OutboundSegment,
) -> GolemReceipt:
    media = await asyncio.to_thread(
        resolve_media,
        segment.media or MediaRef(),
        kind="voice",
        max_bytes=MEDIA_MAX_BYTES,
    )
    # 语音时长解析是纯 Python 逐帧扫描，放到线程里避免阻塞事件循环。
    voice_format, duration = await asyncio.to_thread(_voice_params, media)
    fields = _as_fields(
        receiver=receiver,
        duration=duration,
        format=voice_format,
    )
    if media.kind == "url":
        fields["url"] = media.url
        files: list[MultipartFile] = []
    else:
        files = [
            MultipartFile(
                field="file",
                filename=media.filename,
                data=media.data,
                content_type=media.content_type,
            )
        ]
    return await client.send_multipart(
        "/api/message/voice",
        fields=fields,
        files=files,
        timeout=MEDIA_SEND_TIMEOUT,
    )


async def _send_video(
    client: GolemClient,
    receiver: str,
    segment: OutboundSegment,
) -> GolemReceipt:
    media = await asyncio.to_thread(
        resolve_media,
        segment.media or MediaRef(),
        kind="video",
        max_bytes=MEDIA_MAX_BYTES,
    )
    # 同 _send_image：引用视频目前只带 refer_id，refer 对象支持待 Core 确认。
    fields = _as_fields(receiver=receiver, refer_id=segment.refer_id or None)
    files: list[MultipartFile] = []
    if media.kind == "url":
        fields["video_url"] = media.url
    else:
        files.append(
            MultipartFile(
                field="video_file",
                filename=media.filename,
                data=media.data,
                content_type=media.content_type,
            )
        )

    if segment.thumb is not None:
        thumb = await asyncio.to_thread(
            resolve_media,
            segment.thumb,
            kind="image",
            max_bytes=IMAGE_MAX_BYTES,
        )
        if thumb.kind == "url":
            fields["thumb_url"] = thumb.url
        else:
            files.append(
                MultipartFile(
                    field="thumb_file",
                    filename=thumb.filename,
                    data=thumb.data,
                    content_type=thumb.content_type,
                )
            )

    return await client.send_multipart(
        "/api/message/video",
        fields=fields,
        files=files,
        timeout=MEDIA_SEND_TIMEOUT,
    )


async def _send_file(
    client: GolemClient,
    receiver: str,
    segment: OutboundSegment,
) -> GolemReceipt:
    media = await asyncio.to_thread(
        resolve_media,
        segment.media or MediaRef(),
        kind="file",
        max_bytes=MEDIA_MAX_BYTES,
    )
    name = segment.name or media.filename
    fields = _as_fields(receiver=receiver, name=name)
    if media.kind == "url":
        fields["url"] = media.url
        files: list[MultipartFile] = []
    else:
        files = [
            MultipartFile(
                field="file",
                filename=media.filename,
                data=media.data,
                content_type=media.content_type,
            )
        ]
    return await client.send_multipart(
        "/api/message/file",
        fields=fields,
        files=files,
        timeout=MEDIA_SEND_TIMEOUT,
    )


async def _send_segment(
    client: GolemClient,
    receiver: str,
    segment: OutboundSegment,
) -> GolemReceipt:
    if segment.kind == "quote":
        # 引用接口没有 remind 字段；群聊 @ 只能体现在正文的 "@昵称" 里。
        # golem-core 1.0.4 起 /api/message/quote 要求完整的 refer 对象
        # （type/new_id/from_user/chat_user/content/create_time），同时保留
        # refer_id 以兼容旧版本 Core。
        payload: dict[str, Any] = {
            "receiver": receiver,
            "content": segment.text,
            "refer_id": segment.refer_id,
        }
        if segment.refer:
            payload["refer"] = segment.refer
        try:
            return await client.send_json_message(
                "/api/message/quote",
                payload,
                timeout=MEDIA_SEND_TIMEOUT,
            )
        except GolemNotLoggedInError:
            raise
        except GolemAPIError as exc:
            # 构造不出完整 refer 或 Core 仍拒绝时，退回纯文本，保证消息送达
            # （丢失引用气泡，但群聊/私聊内容照常发出）。
            logger.warning(
                "wechat_golem: quote rejected, falling back to plain text "
                "(receiver=%s): %s",
                receiver,
                exc,
            )
            return await client.send_text(
                receiver,
                segment.text,
                segment.mentions,
            )
    if segment.kind == "text":
        return await client.send_text(receiver, segment.text, segment.mentions)
    if segment.kind == "image":
        return await _send_image(client, receiver, segment)
    if segment.kind == "voice":
        return await _send_voice(client, receiver, segment)
    if segment.kind == "video":
        return await _send_video(client, receiver, segment)
    if segment.kind == "file":
        return await _send_file(client, receiver, segment)
    raise OutboundMediaError(f"unknown outbound segment kind: {segment.kind}")


async def send_outbound_plan(
    client: GolemClient,
    receiver: str,
    plan: OutboundPlan,
    *,
    log_prefix: str = "wechat_golem",
    record_receipt: Callable[[GolemReceipt], None] | None = None,
) -> OutboundResult:
    """逐段发送。单段失败记录后继续；只有全失败时才抛出第一个异常。"""
    result = OutboundResult()

    for segment in plan.segments:
        try:
            receipt = await _send_segment(client, receiver, segment)
        except asyncio.CancelledError:
            raise
        except GolemOutcomeUnknownError as exc:
            result.failed += 1
            result.errors.append(exc)
            logger.error(
                "%s: %s send outcome unknown, NOT retrying (receiver=%s): %s",
                log_prefix,
                segment.kind,
                receiver,
                exc,
            )
        except GolemNotLoggedInError as exc:
            result.failed += 1
            result.errors.append(exc)
            logger.error(
                "%s: %s send failed, wechat not logged in: %s",
                log_prefix,
                segment.kind,
                exc,
            )
        except OutboundMediaError as exc:
            result.failed += 1
            result.errors.append(exc)
            logger.error(
                "%s: cannot send %s (receiver=%s): %s",
                log_prefix,
                segment.kind,
                receiver,
                exc,
            )
        except GolemAPIError as exc:
            result.failed += 1
            result.errors.append(exc)
            logger.error(
                "%s: core rejected %s (receiver=%s): %s",
                log_prefix,
                segment.kind,
                receiver,
                exc,
            )
        except Exception as exc:  # noqa: BLE001 - 单段失败不能中断整条链
            result.failed += 1
            result.errors.append(exc)
            logger.exception(
                "%s: %s send failed (receiver=%s): %s",
                log_prefix,
                segment.kind,
                receiver,
                exc,
            )
        else:
            result.sent += 1
            if record_receipt is not None and receipt is not None:
                try:
                    record_receipt(receipt)
                except Exception as exc:  # noqa: BLE001 - 回执缓存不能影响发送
                    logger.debug(
                        "%s: record receipt failed: %s", log_prefix, exc
                    )
            logger.debug(
                "%s: sent %s new_id=%s receiver=%s",
                log_prefix,
                segment.kind,
                getattr(receipt, "new_id", 0),
                receiver,
            )

    if result.sent == 0 and result.errors:
        raise result.errors[0]
    if result.errors:
        # 已经有内容发出去，绝不把异常抛给上层触发整链重试。
        logger.warning(
            "%s: sent %d segment(s), %d failed (receiver=%s); "
            "not raising to avoid resending successful content",
            log_prefix,
            result.sent,
            result.failed,
            receiver,
        )
    return result


__all__ = [
    "IMAGE_MAX_BYTES",
    "MEDIA_MAX_BYTES",
    "MediaRef",
    "OutboundMediaError",
    "OutboundPlan",
    "OutboundResult",
    "OutboundSegment",
    "ResolvedMedia",
    "estimate_voice_duration_ms",
    "plan_outbound",
    "resolve_media",
    "send_outbound_plan",
    "sniff_voice_format",
    "voice_format_from_name",
]
