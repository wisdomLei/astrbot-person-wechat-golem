"""Golem Core HTTP + SSE 客户端。

只依赖 aiohttp，负责：Bearer 鉴权、统一 envelope、SSE 订阅与指数退避重连、
进程内 seen 去重、文本发送、输入状态、登录状态探测和媒体下载。

错误语义（照抄 relaybot 的 Go 适配器）：

* ``GolemAPIError``：Core 明确返回失败，可安全重试。
* ``GolemNotLoggedInError``：``code=-1`` 且 message 明确表示未登录。
  注意 ``code=-1`` 也用于普通业务校验失败（如“refer_id为必填字段”），
  不能一律当成未登录。
* ``GolemOutcomeUnknownError``：发送请求可能已经到达 Core，但没有拿到确定
  结果（网络错误、5xx、408、429）。调用方绝不能重试，否则可能重复发消息。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from astrbot import logger

DEFAULT_BASE_URL = "http://127.0.0.1:18080"
MIN_RECONNECT_DELAY = 1.0
MAX_RECONNECT_DELAY = 30.0
DEFAULT_SEEN_LIMIT = 10_000
MAX_MEDIA_BYTES = 32 * 1024 * 1024

_NOT_LOGGED_IN_MARKERS_EN = ("not logged", "logged out", "logged_out")
_NOT_LOGGED_IN_MARKERS_ZH = (
    "未登录",
    "没登录",
    "请先登录",
    "登录已失效",
    "登录失效",
)


class GolemError(Exception):
    """Golem 客户端错误基类。"""


class GolemAPIError(GolemError):
    """Core 返回的业务失败。"""

    def __init__(self, code: int, message: str) -> None:
        self.code = code
        self.message = message
        super().__init__(f"core returned code {code}: {message}" if message else f"core returned code {code}")


class GolemNotLoggedInError(GolemAPIError):
    """Core 可达，但微信账号未登录。"""


class GolemOutcomeUnknownError(GolemError):
    """发送结果未知；绝不能重试。"""


class GolemPushDisabledError(GolemError):
    """Core 未启用 SSE/WebSocket 推送渠道（HTTP 503）。"""


class GolemAuthError(GolemError):
    """Core 拒绝了令牌（HTTP 401）。"""


def is_not_logged_in_message(message: str) -> bool:
    lower = (message or "").strip().lower()
    if any(marker in lower for marker in _NOT_LOGGED_IN_MARKERS_EN):
        return True
    return any(marker in (message or "") for marker in _NOT_LOGGED_IN_MARKERS_ZH)


def core_error(code: int, message: str) -> GolemError:
    if code == -1 and is_not_logged_in_message(message):
        return GolemNotLoggedInError(code, message)
    return GolemAPIError(code, message)


def check_envelope(payload: Any) -> Any:
    """校验 ``{"code": 0, "message": "success", "data": ...}`` 并取出 data。"""
    if isinstance(payload, Mapping) and "code" in payload:
        try:
            code = int(payload.get("code"))
        except (TypeError, ValueError):
            code = 0
        message = unwrap_text(payload.get("message"))
        if code != 0:
            raise core_error(code, message)
        return payload.get("data")
    return payload


def unwrap_text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    if isinstance(value, Mapping):
        for key in ("value", "message", "text", "content"):
            text = unwrap_text(value.get(key))
            if text:
                return text
    return ""


def find_new_messages(value: Any, depth: int = 0) -> list[dict[str, Any]]:
    """在同步负载里递归找 NewMessage。

    Core 的不同小版本会推送 ``data.new_message``、``data.new_messages``，
    甚至把 JSON 再包一层字符串；这里按 Go 适配器的策略做深度受限搜索。
    """
    if depth > 6 or value is None:
        return []
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (TypeError, ValueError):
            return []
        return find_new_messages(decoded, depth + 1)
    if isinstance(value, list):
        result: list[dict[str, Any]] = []
        for item in value:
            result.extend(find_new_messages(item, depth + 1))
        return result
    if isinstance(value, Mapping):
        if "content" in value and ("id" in value or "new_id" in value):
            return [dict(value)]
        result = []
        for key in ("new_message", "newMessage", "new_messages", "messages"):
            if key in value:
                result.extend(find_new_messages(value[key], depth + 1))
        if result:
            return result
        for key in ("data", "message", "result"):
            if key in value:
                result.extend(find_new_messages(value[key], depth + 1))
        return result
    return []


def extract_sync_messages(payload: str | bytes | Mapping[str, Any]) -> list[dict[str, Any]]:
    """把一条 SSE data 负载解析成 NewMessage 列表。"""
    if isinstance(payload, (str, bytes)):
        text = payload.decode("utf-8", "replace") if isinstance(payload, bytes) else payload
        text = text.strip()
        if not text:
            return []
        try:
            value: Any = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise GolemAPIError(0, f"invalid sync JSON: {text[:200]}") from exc
    else:
        value = dict(payload)

    value = check_envelope(value)
    if isinstance(value, Mapping) and "type" in value and "data" in value:
        value = value["data"]
    return find_new_messages(value)


def iter_sse_payloads(lines: Iterable[str | bytes]) -> list[str]:
    """解析 SSE 行流，返回所有 data 负载。

    SSE 帧可能由多行 ``data:`` 组成，空行触发分发；注释行（心跳）忽略。
    """
    payloads: list[str] = []
    data_lines: list[str] = []

    def flush() -> None:
        if data_lines:
            payloads.append("\n".join(data_lines))
            data_lines.clear()

    for raw_line in lines:
        line = (
            raw_line.decode("utf-8", "replace")
            if isinstance(raw_line, bytes)
            else raw_line
        )
        line = line.rstrip("\r\n")
        if not line:
            flush()
            continue
        if line.startswith(":"):
            continue
        if line.startswith("data:"):
            data_lines.append(line[5:].strip())
            continue
        if line.startswith(("event:", "id:", "retry:")):
            continue
        # 少数代理会把裸 JSON 直接写进流；按 data 处理。
        data_lines.append(line.strip())
    flush()
    return payloads


def message_dedupe_key(raw: Mapping[str, Any]) -> str:
    """入站去重键：优先 new_id，其次 id，最后原文哈希。"""
    for key in ("new_id", "newId", "id"):
        text = unwrap_text(raw.get(key))
        if text:
            return text
    encoded = json.dumps(
        dict(raw),
        sort_keys=True,
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    return "raw:" + hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class MultipartFile:
    """multipart/form-data 里的一个文件字段。"""

    field: str
    filename: str
    data: bytes
    content_type: str = "application/octet-stream"


def encode_multipart(
    fields: Mapping[str, Any],
    files: Sequence[MultipartFile],
) -> tuple[bytes, str]:
    """手工编码 multipart/form-data，返回 (body, content_type)。

    自己拼 body 而不是用 aiohttp.FormData，是为了让单测能直接检查请求体，
    也避免把文件对象留给会话生命周期管理。空值字段会被跳过，与
    relaybot 的 postFormSend 一致。
    """
    boundary = "----wechat-golem-" + uuid.uuid4().hex
    chunks: list[bytes] = []
    for key, value in fields.items():
        if value is None or str(value) == "":
            continue
        chunks.append(
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="{key}"\r\n\r\n'
                f"{value}\r\n"
            ).encode("utf-8")
        )
    for item in files:
        safe_name = (
            item.filename.replace('"', "_")
            .replace("\r", "")
            .replace("\n", "")
        )
        chunks.append(
            (
                f'--{boundary}\r\n'
                f'Content-Disposition: form-data; name="{item.field}"; '
                f'filename="{safe_name}"\r\n'
                f"Content-Type: {item.content_type}\r\n\r\n"
            ).encode("utf-8")
        )
        chunks.append(item.data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("utf-8"))
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


@dataclass(frozen=True)
class GolemReceipt:
    """发送回执。"""

    core_id: int = 0
    new_id: int = 0
    client_id: str = ""
    create_time: int = 0
    server_time: int = 0
    code: int = 0
    raw: dict[str, Any] | None = None


def parse_receipt(data: Any) -> GolemReceipt:
    """解析 POST /api/message/text 的 data，字段兼容 list 和单对象。"""
    payload: Any = data
    if isinstance(payload, Mapping):
        items = payload.get("list")
        if isinstance(items, list) and items:
            payload = items[0]
    elif isinstance(payload, list) and payload:
        payload = payload[0]
    if not isinstance(payload, Mapping):
        return GolemReceipt()

    def as_int(key: str) -> int:
        text = unwrap_text(payload.get(key))
        try:
            # 消息 ID 可能超过 2^53，不能先转 float。
            return int(text)
        except (TypeError, ValueError):
            pass
        try:
            return int(float(text))
        except (TypeError, ValueError):
            return 0

    client_id = unwrap_text(payload.get("client_id")) or unwrap_text(
        payload.get("clientId")
    )
    return GolemReceipt(
        core_id=as_int("id"),
        new_id=as_int("new_id") or as_int("newId"),
        client_id=client_id,
        create_time=as_int("create_time"),
        server_time=as_int("server_time"),
        code=as_int("code"),
        raw=dict(payload),
    )


def decode_buffer(raw: Any) -> bytes:
    """解码 Core 返回的字节缓冲区。

    兼容 JSON 整数数组（可能被序列化成浮点）和 base64 字符串两种形式。
    """
    if raw is None:
        return b""
    if isinstance(raw, list):
        result = bytearray()
        for value in raw:
            try:
                number = int(float(value))
            except (TypeError, ValueError):
                raise GolemError("unsupported buffer encoding") from None
            if number < 0 or number > 255:
                raise GolemError("invalid byte in Core buffer")
            result.append(number)
        return bytes(result)
    if isinstance(raw, str):
        cleaned = "".join(raw.split())
        cleaned += "=" * ((-len(cleaned)) % 4)
        try:
            return base64.b64decode(cleaned, validate=True)
        except (ValueError, TypeError) as exc:
            raise GolemError(f"invalid base64 buffer: {exc}") from exc
    raise GolemError("unsupported buffer encoding")


@dataclass(frozen=True)
class GolemLoginStatus:
    online: bool
    username: str
    raw: Any = None


def parse_login_status(data: Any) -> GolemLoginStatus:
    """解析 /api/login/status 的 data，兼容字符串与对象两种写法。"""
    if isinstance(data, str):
        lower = data.strip().lower()
        if any(marker in lower for marker in _NOT_LOGGED_IN_MARKERS_EN):
            return GolemLoginStatus(False, "", data)
        if any(marker in data for marker in _NOT_LOGGED_IN_MARKERS_ZH):
            return GolemLoginStatus(False, "", data)
        online = lower in ("online", "true", "1", "yes", "connected", "logged_in")
        if lower in ("offline", "false", "0", "no", "disconnected"):
            online = False
        return GolemLoginStatus(online, "", data)

    if isinstance(data, Mapping):
        status_text = unwrap_text(data.get("status")).strip().lower()
        raw_online = data.get("online")
        online_flag = raw_online is True or (
            isinstance(raw_online, str)
            and raw_online.strip().lower() in ("true", "1", "yes", "online")
        )
        online = online_flag or status_text in (
            "online",
            "connected",
            "logged_in",
            "已登录",
            "在线",
        )
        if status_text in ("offline", "disconnected", "logged_out", "未登录", "离线"):
            online = False
        user = data.get("user") or data.get("account") or data.get("profile")
        username = ""
        if isinstance(user, Mapping):
            username = (
                unwrap_text(user.get("username"))
                or unwrap_text(user.get("wxid"))
                or unwrap_text(user.get("id"))
            )
        if not username:
            username = (
                unwrap_text(data.get("username"))
                or unwrap_text(data.get("wxid"))
            )
        return GolemLoginStatus(online, username, data)

    return GolemLoginStatus(False, "", data)


def parse_contact_details(data: Any) -> dict[str, dict[str, Any]]:
    """解析 POST /api/contact/detail 的 data.contact_list。

    返回 ``username -> {nickname, display_name, remark, members}``；群联系人
    的 ``members.list`` 会展开成 ``成员 username -> display_name/昵称``。
    """
    if not isinstance(data, Mapping):
        return {}
    contact_list = data.get("contact_list")
    if not isinstance(contact_list, list):
        return {}

    result: dict[str, dict[str, Any]] = {}
    for item in contact_list:
        if not isinstance(item, Mapping):
            continue
        username = unwrap_text(item.get("username"))
        if not username:
            continue

        members: dict[str, str] = {}
        members_raw = item.get("members")
        if isinstance(members_raw, Mapping):
            entries = members_raw.get("list")
            if isinstance(entries, list):
                for entry in entries:
                    if not isinstance(entry, Mapping):
                        continue
                    member_username = unwrap_text(entry.get("username"))
                    if not member_username:
                        continue
                    members[member_username] = (
                        unwrap_text(entry.get("display_name"))
                        or unwrap_text(entry.get("nickname"))
                        or member_username
                    )

        result[username] = {
            "nickname": unwrap_text(item.get("nickname")),
            "display_name": unwrap_text(item.get("display_name")),
            "remark": unwrap_text(item.get("remark")),
            "members": members,
        }
    return result


async def read_response_body(response: Any, max_bytes: int) -> bytes:
    """分块读到 EOF，并校验未超过上限、未短于 Content-Length。

    aiohttp 的 ``response.content.read(max_bytes + 1)`` 在服务端提前断开时
    仍会返回已收到的前缀；若响应带 Content-Length，这里将其与实际读取
    长度比对，提前发现截断的媒体响应。
    """
    expected: int | None = None
    content_length = getattr(response, "content_length", None)
    if content_length is None:
        headers = getattr(response, "headers", None) or {}
        raw_length = headers.get("Content-Length")
        if raw_length is not None:
            try:
                content_length = int(raw_length)
            except (TypeError, ValueError):
                content_length = None
    if content_length is not None:
        try:
            parsed_length = int(content_length)
        except (TypeError, ValueError):
            parsed_length = -1
        if parsed_length >= 0:
            expected = parsed_length
            if expected > max_bytes:
                raise GolemAPIError(0, "media exceeds size limit")
    content = response.content
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = await content.read(64 * 1024)
        if not chunk:
            break
        total += len(chunk)
        if total > max_bytes:
            raise GolemAPIError(0, "media exceeds size limit")
        chunks.append(chunk)
    if expected is not None and total < expected:
        raise GolemAPIError(
            0,
            f"incomplete media download: got {total} of {expected} bytes",
        )
    return b"".join(chunks)


class GolemClient:
    """一个 Golem Core 实例的 HTTP 客户端。"""

    def __init__(
        self,
        *,
        adapter_id: str,
        base_url: str = DEFAULT_BASE_URL,
        token: str = "",
        token_file: str = "",
        request_timeout: float = 15.0,
        seen_limit: int = DEFAULT_SEEN_LIMIT,
    ) -> None:
        self.adapter_id = adapter_id
        self.base_url = (base_url or DEFAULT_BASE_URL).strip().rstrip("/")
        self.request_timeout = max(1.0, float(request_timeout))
        self.seen_limit = max(1, int(seen_limit))
        self.token = self._load_token(token, token_file)
        self._token_source = "config" if token.strip() else ("file" if self.token else "")
        self._session: aiohttp.ClientSession | None = None
        self._closing = False
        self._close_event = asyncio.Event()
        self._seen: OrderedDict[str, None] = OrderedDict()

        if self._token_source == "file":
            logger.info(
                "wechat_golem(%s): token loaded from token_file.",
                self.adapter_id,
            )
        elif not self.token:
            logger.info(
                "wechat_golem(%s): no token configured; only works if core has no token.",
                self.adapter_id,
            )

    @staticmethod
    def _load_token(token: str, token_file: str) -> str:
        configured = (token or "").strip()
        if configured:
            return configured
        path_text = (token_file or "").strip()
        if not path_text:
            return ""
        try:
            content = Path(path_text).expanduser().read_text(encoding="utf-8-sig")
        except OSError as exc:
            # 只记录路径和错误类型，绝不记录文件内容。
            logger.error(
                "wechat_golem: cannot read token_file %s: %s",
                path_text,
                exc,
            )
            return ""
        lines = [line.strip() for line in content.splitlines() if line.strip()]
        return lines[0] if lines else ""

    # ------------------------------------------------------------------ HTTP

    def _url(self, path: str) -> str:
        return f"{self.base_url}/{path.lstrip('/')}"

    def _headers(self, *, accept: str, json_body: bool = False) -> dict[str, str]:
        headers = {"Accept": accept}
        if json_body:
            headers["Content-Type"] = "application/json"
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=self.request_timeout)
            )
        return self._session

    async def close(self) -> None:
        self._closing = True
        self._close_event.set()
        if self._session is not None and not self._session.closed:
            await self._session.close()
        self._session = None

    async def _request_json(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        payload: Any = None,
        timeout: float | None = None,
        send: bool = False,
        data: bytes | None = None,
        content_type: str = "",
    ) -> Any:
        session = await self.ensure_session()
        timeout_obj = aiohttp.ClientTimeout(
            total=timeout if timeout is not None else self.request_timeout
        )
        headers = self._headers(
            accept="application/json",
            json_body=payload is not None and data is None,
        )
        request_body: dict[str, Any] = (
            {"json": payload} if data is None else {"data": data}
        )
        if data is not None:
            headers["Content-Type"] = content_type
        try:
            async with session.request(
                method,
                self._url(path),
                params=params,
                headers=headers,
                timeout=timeout_obj,
                **request_body,
            ) as response:
                text = await response.text()
                if response.status >= 400:
                    detail = f"HTTP {response.status}: {text[:500]}"
                    if send and (
                        response.status >= 500
                        or response.status in (408, 429)
                    ):
                        raise GolemOutcomeUnknownError(detail)
                    if response.status == 401:
                        raise GolemAuthError(detail)
                    raise GolemAPIError(response.status, detail)
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            if send:
                raise GolemOutcomeUnknownError(str(exc)) from exc
            raise GolemError(f"{method} {path} failed: {exc}") from exc

        if not text.strip():
            return None
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise GolemAPIError(
                0,
                f"invalid JSON response: {text[:200]}",
            ) from exc
        return check_envelope(parsed)

    # --------------------------------------------------------------- 业务 API

    async def send_text(
        self,
        receiver: str,
        content: str,
        mentions: Iterable[str] | None = None,
    ) -> GolemReceipt:
        """发送文本。出现 GolemOutcomeUnknownError 时调用方绝不能重试。"""
        receiver = (receiver or "").strip()
        if not receiver:
            raise ValueError("send target is empty")
        if not content.strip():
            raise ValueError("send text is empty")
        payload = {
            "content": content,
            "receiver": receiver,
            "remind": ",".join(mentions or []),
        }
        data = await self._request_json(
            "POST",
            "/api/message/text",
            payload=payload,
            send=True,
        )
        return parse_receipt(data)

    async def send_multipart(
        self,
        path: str,
        *,
        fields: Mapping[str, Any],
        files: Sequence[MultipartFile] = (),
        timeout: float | None = None,
    ) -> GolemReceipt:
        """发送 multipart 消息（图片/语音/视频/文件）。错误语义同 send_text。"""
        body, content_type = encode_multipart(fields, files)
        data = await self._request_json(
            "POST",
            path,
            data=body,
            content_type=content_type,
            timeout=timeout,
            send=True,
        )
        return parse_receipt(data)

    async def send_json_message(
        self,
        path: str,
        payload: Mapping[str, Any],
        *,
        timeout: float | None = None,
    ) -> GolemReceipt:
        """发送 JSON 消息（引用/拍一拍）。错误语义同 send_text。"""
        data = await self._request_json(
            "POST",
            path,
            payload=dict(payload),
            timeout=timeout,
            send=True,
        )
        return parse_receipt(data)

    async def start_typing(self, receiver: str) -> None:
        await self._request_json(
            "POST",
            "/api/message/start",
            params={"receiver": receiver},
        )

    async def stop_typing(self, receiver: str) -> None:
        await self._request_json(
            "POST",
            "/api/message/stop",
            params={"receiver": receiver},
        )

    async def get_login_status(self) -> GolemLoginStatus:
        data = await self._request_json("GET", "/api/login/status")
        return parse_login_status(data)

    async def get_contact_details(
        self,
        usernames: Sequence[str],
        *,
        timeout: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """POST /api/contact/detail，批量取联系人/群信息和群成员。"""
        targets = [str(item).strip() for item in usernames if str(item).strip()]
        if not targets:
            return {}
        data = await self._request_json(
            "POST",
            "/api/contact/detail",
            payload=targets,
            timeout=timeout,
        )
        return parse_contact_details(data)

    async def download_media(
        self,
        url: str,
        *,
        max_bytes: int = MAX_MEDIA_BYTES,
    ) -> tuple[bytes, str]:
        """下载媒体（P0 未使用，留给 P1 图片/语音）。"""
        target = url if url.startswith(("http://", "https://")) else self._url(url)
        session = await self.ensure_session()
        try:
            async with session.get(
                target,
                headers=self._headers(accept="*/*"),
                timeout=aiohttp.ClientTimeout(total=60),
            ) as response:
                if response.status >= 400:
                    text = await response.text()
                    raise GolemAPIError(
                        response.status,
                        f"download failed: HTTP {response.status}: {text[:200]}",
                    )
                data = await read_response_body(response, max_bytes)
                return data, response.headers.get("Content-Type", "")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise GolemError(f"download failed: {exc}") from exc

    # ------------------------------------------------------- 入站媒体下载

    async def _request_binary(
        self,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        accept: str = "*/*",
        max_bytes: int = MAX_MEDIA_BYTES,
        timeout: float = 60.0,
    ) -> tuple[bytes, str]:
        """GET 一个返回二进制正文的 Core 接口。

        Core 在失败时可能仍返回 HTTP 200 的 JSON envelope，因此正文若被
        标记为 JSON 就按 envelope 解析并抛出业务错误，避免把错误 JSON
        当成图片/语音写进磁盘。
        """
        session = await self.ensure_session()
        try:
            async with session.get(
                self._url(path),
                params=params,
                headers=self._headers(accept=accept),
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status >= 400:
                    try:
                        error_body = await read_response_body(response, max_bytes)
                    except GolemAPIError:
                        error_body = b""
                    raise GolemAPIError(
                        response.status,
                        f"download failed: HTTP {response.status}: "
                        f"{error_body[:200]!r}",
                    )
                data = await read_response_body(response, max_bytes)
                content_type = response.headers.get("Content-Type", "")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise GolemError(f"GET {path} failed: {exc}") from exc

        if content_type.lower().startswith("application/json"):
            try:
                parsed = json.loads(data.decode("utf-8", "replace"))
            except (TypeError, ValueError):
                # 用户发来的 .json 附件也可能带这个 Content-Type，不能
                # 因解析失败就当成错误；只有真正的 envelope 才拦截。
                return data, content_type
            if (
                isinstance(parsed, Mapping)
                and "code" in parsed
                and "message" in parsed
            ):
                check_envelope(parsed)
                raise GolemAPIError(0, "core returned JSON instead of media")
        return data, content_type

    async def download_external(
        self,
        url: str,
        *,
        max_bytes: int = MAX_MEDIA_BYTES,
        timeout: float = 60.0,
    ) -> tuple[bytes, str]:
        """下载外部 CDN 地址（表情、旧版图片 URL）。

        这里绝不能带 Core 的 Bearer token：目标主机不是本机 Core。
        """
        target = (url or "").strip()
        if not target.startswith(("http://", "https://")):
            raise GolemError("external media URL must use http or https")
        session = await self.ensure_session()
        try:
            async with session.get(
                target,
                headers={"Accept": "*/*"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                if response.status >= 400:
                    raise GolemAPIError(
                        response.status,
                        f"external download HTTP {response.status}",
                    )
                data = await read_response_body(response, max_bytes)
                content_type = response.headers.get("Content-Type", "")
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            raise GolemError(f"external download failed: {exc}") from exc
        return data, content_type

    async def download_cdn_media(
        self,
        kind: str,
        file_id: str,
        key: str,
        *,
        name: str = "",
        max_bytes: int = MAX_MEDIA_BYTES,
    ) -> tuple[bytes, str]:
        """GET /api/cdn/download/{image,video,file}。

        ``file_id``/``key`` 来自消息 XML 的 cdn*url / aeskey 字段。Core
        会自行校验解密后的大小，因此不要传 XML 里的 length（那是原图
        大小，常与 CDN 正文不一致）。
        """
        file_id = (file_id or "").strip()
        key = (key or "").strip()
        if not file_id or not key:
            raise GolemAPIError(0, "cdn download needs id and key")
        params: dict[str, Any] = {"id": file_id, "key": key}
        if name:
            params["name"] = name
        return await self._request_binary(
            f"/api/cdn/download/{kind}",
            params=params,
            max_bytes=max_bytes,
        )

    async def download_voice(
        self,
        message_id: int,
        new_id: int,
        size: int,
        *,
        name: str = "voice.silk",
        max_bytes: int = MAX_MEDIA_BYTES,
    ) -> tuple[bytes, str]:
        """GET /api/message/download/voice，返回编码后的原始语音正文。"""
        if message_id <= 0 and new_id <= 0:
            raise GolemAPIError(0, "voice download needs a message id")
        if size <= 0:
            raise GolemAPIError(0, "voice download needs a non-zero size")
        params: dict[str, Any] = {"size": int(size)}
        if message_id > 0:
            params["id"] = int(message_id)
        if new_id > 0:
            params["new_id"] = int(new_id)
        if name:
            params["name"] = name
        return await self._request_binary(
            "/api/message/download/voice",
            params=params,
            accept="application/octet-stream,application/json",
            max_bytes=max_bytes,
        )

    async def transcribe_voice(
        self,
        message_id: int,
        new_id: int,
        size: int,
        format_code: int = 0,
    ) -> str:
        """GET /api/message/transcribe/voice，返回识别文字。

        未识别出文字时 Core 可能返回 code=-104 或空字符串，两者都按空
        转写处理，不向调用方抛错。
        """
        if message_id <= 0 and new_id <= 0:
            return ""
        if size <= 0:
            return ""
        params: dict[str, Any] = {"size": int(size)}
        if message_id > 0:
            params["id"] = int(message_id)
        if new_id > 0:
            params["new_id"] = int(new_id)
        if format_code >= 0:
            params["format"] = int(format_code)
        try:
            data = await self._request_json(
                "GET",
                "/api/message/transcribe/voice",
                params=params,
                # 文档写明最长等待两分钟，这里留一点余量。
                timeout=125.0,
            )
        except GolemAPIError as exc:
            if exc.code == -104:
                return ""
            raise
        return unwrap_text(data).strip()

    async def download_message_image(
        self,
        message_id: int,
        new_id: int,
        sender: str,
        size: int,
        *,
        max_bytes: int = MAX_MEDIA_BYTES,
    ) -> tuple[bytes, str]:
        """POST /api/message/download/image：按消息 ID 取原图。

        CDN 直连失败时的兜底。Core 把图片字节放在 JSON 里（整数数组或
        base64 字符串），且可能一次只给第一段。
        """
        if message_id <= 0 and new_id <= 0:
            raise GolemAPIError(0, "image download needs a message id")
        sender = (sender or "").strip()
        if not sender:
            raise GolemAPIError(0, "image download needs a sender")
        data = await self._request_json(
            "POST",
            "/api/message/download/image",
            payload={
                "id": int(message_id),
                "new_id": int(new_id),
                "sender": sender,
                "size": int(size),
            },
            timeout=60.0,
        )
        if not isinstance(data, Mapping):
            raise GolemAPIError(0, "invalid image download response")
        chunk = data.get("chunk")
        raw = chunk.get("data") if isinstance(chunk, Mapping) else None
        content = decode_buffer(raw)
        if not content:
            raise GolemAPIError(0, "core returned an empty image")
        if len(content) > max_bytes:
            raise GolemAPIError(0, "downloaded image is too large")
        total = int(data.get("size") or 0)
        if total > 0 and len(content) < total:
            raise GolemAPIError(
                0,
                f"core returned an incomplete image: {len(content)}/{total}",
            )
        return content, ""

    # ------------------------------------------------------------------ SSE

    async def _stream_once(self) -> AsyncIterator[str]:
        session = await self.ensure_session()
        timeout = aiohttp.ClientTimeout(
            total=None,
            connect=min(15.0, self.request_timeout),
            sock_read=60.0,
        )
        async with session.get(
            self._url("/api/message/sync"),
            headers=self._headers(accept="text/event-stream"),
            timeout=timeout,
        ) as response:
            if response.status == 401:
                raise GolemAuthError(
                    f"HTTP 401: {(await response.text())[:300]}"
                )
            if response.status == 503:
                raise GolemPushDisabledError(
                    "HTTP 503: enable push.channels = [\"sse\"] in core config"
                )
            if response.status >= 400:
                raise GolemAPIError(
                    response.status,
                    f"sync returned HTTP {response.status}: "
                    f"{(await response.text())[:300]}",
                )

            content_type = response.headers.get("Content-Type", "").lower()
            if "application/json" in content_type:
                body = await response.text()
                for payload in iter_sse_payloads(body.splitlines()):
                    yield payload
                return

            data_lines: list[str] = []
            async for raw_line in response.content:
                line = raw_line.decode("utf-8", "replace").rstrip("\r\n")
                if not line:
                    if data_lines:
                        yield "\n".join(data_lines)
                        data_lines.clear()
                    continue
                if line.startswith(":"):
                    continue  # 心跳
                if line.startswith("data:"):
                    data_lines.append(line[5:].strip())
                    continue
                if line.startswith(("event:", "id:", "retry:")):
                    continue
                data_lines.append(line.strip())
            if data_lines:
                yield "\n".join(data_lines)

    def _remember_seen(self, key: str) -> None:
        self._seen[key] = None
        self._seen.move_to_end(key)
        while len(self._seen) > self.seen_limit:
            self._seen.popitem(last=False)

    def is_seen(self, key: str) -> bool:
        return key in self._seen

    async def _interruptible_sleep(self, delay: float) -> None:
        try:
            await asyncio.wait_for(self._close_event.wait(), timeout=delay)
        except TimeoutError:
            pass

    async def stream_messages(self) -> AsyncIterator[dict[str, Any]]:
        """订阅 /api/message/sync，断线后指数退避重连（1s -> 30s）。"""
        delay = MIN_RECONNECT_DELAY
        while not self._closing:
            received = 0
            try:
                logger.debug(
                    "wechat_golem(%s): subscribing %s/api/message/sync",
                    self.adapter_id,
                    self.base_url,
                )
                async for payload in self._stream_once():
                    for raw in extract_sync_messages(payload):
                        key = message_dedupe_key(raw)
                        if self.is_seen(key):
                            logger.debug(
                                "wechat_golem(%s): skip duplicate new_id=%s",
                                self.adapter_id,
                                key,
                            )
                            continue
                        self._remember_seen(key)
                        received += 1
                        yield raw
                if self._closing:
                    break
                logger.warning(
                    "wechat_golem(%s): event stream ended, reconnecting in %.1fs",
                    self.adapter_id,
                    delay,
                )
            except asyncio.CancelledError:
                raise
            except GolemAuthError as exc:
                logger.error(
                    "wechat_golem(%s): core rejected the token (401), will retry "
                    "with backoff; check token/token_file: %s",
                    self.adapter_id,
                    exc,
                )
            except GolemPushDisabledError as exc:
                logger.error(
                    "wechat_golem(%s): core push is disabled: %s",
                    self.adapter_id,
                    exc,
                )
            except GolemNotLoggedInError as exc:
                logger.warning(
                    "wechat_golem(%s): wechat is not logged in yet: %s",
                    self.adapter_id,
                    exc,
                )
            except Exception as exc:  # noqa: BLE001 - 重连循环必须吞掉所有异常
                logger.warning(
                    "wechat_golem(%s): sync disconnected: %s",
                    self.adapter_id,
                    exc,
                )
            if self._closing:
                break
            if received:
                delay = MIN_RECONNECT_DELAY
            await self._interruptible_sleep(delay)
            delay = min(delay * 2, MAX_RECONNECT_DELAY)
