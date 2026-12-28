"""合并转发记录的本地小索引：渲染文本 + 图片下载元数据。

线上实测（0.4.1 之后的排查）：群里先「合并转发」再「引用它 @bot」时，
``refermsg`` 里嵌的 type=19 副本是精简版（``<datalist count="0"/>``），
既没有条目文本，也没有任何 ``cdn*`` 字段；Golem Core 也没有「按消息 id 取
原消息 XML」的接口。因此引用场景里需要适配器自己保留一份小的转发索引。

本模块在转发入站时把两类数据写进适配器自己的有界缓存：

* 渲染后的逐行文本（供引用文本回查）；
* 每个图片条目的 CDN 下载标识（``cdndataurl/cdndatakey`` 等），
  以及下载成功后落盘的本地路径。

索引永远写在 ``plugin_data/wechat_golem/forward_records/<hex(scope)>.json``，
不探测、不读取其它插件目录，也不会替未安装的插件创建目录。写入/读取失败
都不影响入站事件。文件是「读-改-写 + 原子替换」，每个 scope 有条目数、
字节数和保留时长（默认 7 天）三重上限；只保存文本和下载标识，不保存原始
XML，也不依赖其它插件 import。
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from astrbot import logger

from .golem_recall import scope_dir_name

FORWARD_INDEX_TTL_S = 7 * 24 * 3600
"""单条索引的保留时长（秒）；引用通常发生在转发后的几分钟内。"""

FORWARD_INDEX_MAX_ENTRIES = 200
"""每个会话最多保留的转发记录条数，超出按时间淘汰最旧的。"""

FORWARD_INDEX_MAX_BYTES = 2 * 1024 * 1024
"""单个 scope 索引文件的大小上限；超出时继续淘汰最旧条目。"""

FORWARD_INDEX_MAX_SCOPES = 24
"""跨会话回退时最多检查的索引文件数。"""

FORWARD_INDEX_LOOKUP_BUDGET_S = 1.0
"""一次回查的总耗时上限（秒）。"""

FORWARD_INDEX_MAX_TEXT_CHARS = 8000
"""索引里保留的渲染文本上限（渲染本身已有 6000 字总长上限）。"""

FORWARD_INDEX_MAX_IMAGES = 20
"""单条记录最多保留的图片元数据条数（与解析侧硬上限对齐）。"""

FORWARD_INDEX_SOURCE = "wechat_golem_forward_index"

FORWARD_EXPIRED_NOTICE = "（转发内容已过期，无法展开）"
"""引用命中过期索引（有记录但已超出保留期）时追加的提示。"""

FORWARD_UNAVAILABLE_NOTICE = "（转发内容无法展开）"
"""引用转发卡片但本地索引里完全没有对应记录时追加的提示。"""

_STRING_KEYS = (
    "url",
    "thumb_url",
    "file_id",
    "key",
    "mid_file_id",
    "mid_key",
    "alt_file_id",
    "alt_key",
    "local_path",
)


def _text(value: Any, limit: int = 0) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float)):
        text = str(int(value)) if float(value).is_integer() else str(value)
    elif isinstance(value, str):
        text = value.strip()
    else:
        return ""
    if limit > 0 and len(text) > limit:
        text = text[:limit]
    return text


def _id_list(values: Iterable[Any]) -> tuple[str, ...]:
    """归一化消息 id 候选；去空、去重，保持调用方给出的优先级。"""
    if isinstance(values, (str, bytes)):
        values = (values,)
    result: list[str] = []
    for value in values if isinstance(values, Iterable) else ():
        text = _text(value, 64)
        if text and text != "0" and text not in result:
            result.append(text)
    return tuple(result)


def _image_payload(image: Mapping[str, Any]) -> dict[str, Any] | None:
    """把一条图片元数据清洗成可落盘的小字典；没有可下载标识时丢弃。"""
    if not isinstance(image, Mapping):
        return None
    payload: dict[str, Any] = {}
    for key in _STRING_KEYS:
        value = _text(image.get(key), 1024)
        if value:
            payload[key] = value
    try:
        size = int(image.get("size") or 0)
    except (TypeError, ValueError):
        size = 0
    if size > 0:
        payload["size"] = size
    if not any(
        payload.get(key)
        for key in ("url", "thumb_url", "file_id", "alt_file_id")
    ):
        return None
    return payload


@dataclass(frozen=True)
class ForwardIndexEntry:
    """一次命中：原转发的渲染文本与图片下载元数据。"""

    message_id: str
    ids: tuple[str, ...]
    text: str
    images: tuple[Mapping[str, Any], ...] = ()
    recorded_at: float = 0.0
    source: str = field(default=FORWARD_INDEX_SOURCE)


def _entry_from_value(
    key: str,
    value: Any,
    *,
    now: float,
    ttl_s: int,
) -> ForwardIndexEntry | None:
    if not isinstance(value, Mapping):
        return None
    try:
        recorded_at = float(value.get("ts") or 0)
    except (TypeError, ValueError):
        recorded_at = 0.0
    if ttl_s > 0 and now - recorded_at > ttl_s:
        return None
    ids = _id_list(value.get("ids") or (key,))
    if not ids:
        return None
    images: list[Mapping[str, Any]] = []
    raw_images = value.get("images")
    if isinstance(raw_images, list):
        for image in raw_images[:FORWARD_INDEX_MAX_IMAGES]:
            payload = _image_payload(image)
            if payload is not None:
                images.append(payload)
    text = _text(value.get("text"), FORWARD_INDEX_MAX_TEXT_CHARS)
    return ForwardIndexEntry(
        message_id=_text(value.get("message_id"), 64) or ids[0],
        ids=ids,
        text=text,
        images=tuple(images),
        recorded_at=recorded_at,
    )


class ForwardImageIndex:
    """按 scope 保存转发记录文本与图片元数据的有界索引。"""

    def __init__(
        self,
        root: str | Path,
        *,
        fallback_roots: Iterable[str | Path] = (),
        ttl_s: int = FORWARD_INDEX_TTL_S,
        max_entries: int = FORWARD_INDEX_MAX_ENTRIES,
        max_bytes: int = FORWARD_INDEX_MAX_BYTES,
        clock: Any = None,
    ) -> None:
        self.root = Path(root)
        self.fallback_roots: list[Path] = []
        seen = {str(self.root)}
        for item in fallback_roots or ():
            path = Path(item)
            key = str(path)
            if key in seen:
                continue
            seen.add(key)
            self.fallback_roots.append(path)
        self.ttl_s = max(0, int(ttl_s))
        self.max_entries = max(1, int(max_entries))
        self.max_bytes = max(1024, int(max_bytes))
        self._clock = clock or time.time
        self._write_lock = threading.Lock()

    def _roots(self) -> list[Path]:
        return [self.root, *self.fallback_roots]

    # ---------------------------------------------------------------- 写入

    @staticmethod
    def _path_for_root(root: Path, scope: str) -> Path | None:
        directory = scope_dir_name(scope)
        if not directory:
            return None
        return root / f"{directory}.json"

    def _path_for(self, scope: str) -> Path | None:
        return self._path_for_root(self.root, scope)

    def _load(self, path: Path) -> dict[str, Any]:
        """读一个索引文件；损坏、过大或结构不对时返回空表。"""
        try:
            if path.stat().st_size > self.max_bytes:
                logger.debug(
                    "wechat_golem: forward index %s too large, ignored",
                    path.name,
                )
                return {}
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError, RecursionError):
            return {}
        if not isinstance(raw, Mapping):
            return {}
        entries = raw.get("entries")
        return dict(entries) if isinstance(entries, Mapping) else {}

    def _serialize(self, scope: str, entries: Mapping[str, Any]) -> str:
        return json.dumps(
            {"version": 1, "scope": scope, "entries": entries},
            ensure_ascii=False,
            separators=(",", ":"),
        )

    def _prune(
        self,
        entries: dict[str, Any],
        *,
        now: float,
        scope: str,
    ) -> str:
        """按 TTL、条数、字节数淘汰最旧条目，返回最终序列化文本。"""
        alive: dict[str, Any] = {}
        for key, value in entries.items():
            if not isinstance(value, Mapping):
                continue
            try:
                recorded_at = float(value.get("ts") or 0)
            except (TypeError, ValueError):
                continue
            if self.ttl_s > 0 and now - recorded_at > self.ttl_s:
                continue
            alive[str(key)] = value

        def ordered() -> list[tuple[str, Any]]:
            def stamp(item: tuple[str, Any]) -> float:
                try:
                    return float(item[1].get("ts") or 0)
                except (TypeError, ValueError, AttributeError):
                    return 0.0

            return sorted(alive.items(), key=stamp)

        if len(alive) > self.max_entries:
            for key, _ in ordered()[: len(alive) - self.max_entries]:
                alive.pop(key, None)

        payload = self._serialize(scope, alive)
        while len(payload.encode("utf-8")) > self.max_bytes and alive:
            key, _ = ordered()[0]
            alive.pop(key, None)
            payload = self._serialize(scope, alive)
        return payload

    def record(
        self,
        scope: str,
        message_ids: Iterable[Any],
        *,
        text: str = "",
        images: Iterable[Mapping[str, Any]] = (),
        timestamp: float | None = None,
    ) -> bool:
        """写入/更新一条转发记录；任何失败都只返回 ``False``。"""
        scope_text = _text(scope, 512)
        ids = _id_list(message_ids)
        if not scope_text or not ids:
            return False
        payload_images = [
            payload
            for image in list(images)[:FORWARD_INDEX_MAX_IMAGES]
            if (payload := _image_payload(image)) is not None
        ]
        body = _text(text, FORWARD_INDEX_MAX_TEXT_CHARS)
        if not payload_images and not body:
            return False
        if self._path_for(scope_text) is None:
            return False
        now = float(timestamp if timestamp is not None else self._clock())

        with self._write_lock:
            last_error: Exception | None = None
            for root in self._roots():
                target = self._path_for_root(root, scope_text)
                if target is None:
                    continue
                temp: Path | None = None
                try:
                    entries = self._load(target)
                    # 同一个消息可能因重投递重复入站：任何候选 id 命中旧条目
                    # 都先清掉，保证每个消息只留一份。
                    for key in list(entries):
                        value = entries[key]
                        if not isinstance(value, Mapping):
                            entries.pop(key, None)
                            continue
                        existing = set(_id_list(value.get("ids") or (key,)))
                        if existing & set(ids):
                            entries.pop(key, None)
                    entries[ids[0]] = {
                        "ts": now,
                        "at": datetime.fromtimestamp(now).isoformat(timespec="seconds"),
                        "message_id": ids[0],
                        "ids": list(ids),
                        "text": body,
                        "images": payload_images,
                    }
                    serialized = self._prune(entries, now=now, scope=scope_text)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    temp = target.with_name(f"{target.name}.tmp")
                    temp.write_text(serialized, encoding="utf-8")
                    os.replace(temp, target)
                    return True
                except Exception as exc:  # noqa: BLE001 - 索引绝不能影响入站
                    last_error = exc
                    if temp is not None:
                        try:
                            temp.unlink()
                        except OSError:
                            pass
                    continue
            if last_error is not None:
                logger.warning(
                    "wechat_golem: forward index write failed scope=%s: %s",
                    scope_text,
                    last_error,
                )
            return False

    # ---------------------------------------------------------------- 查询

    def _lookup_file(
        self,
        path: Path,
        targets: set[str],
        *,
        now: float,
    ) -> ForwardIndexEntry | None:
        entry, _ = self._lookup_file_status(path, targets, now=now)
        return entry

    def _lookup_file_status(
        self,
        path: Path,
        targets: set[str],
        *,
        now: float,
    ) -> tuple[ForwardIndexEntry | None, bool]:
        """返回 ``(命中条目, 是否只命中了过期条目)``。

        当一条记录存在、消息 id 对得上，但已超过保留期时，条目本身会被
        ``_entry_from_value`` 过滤掉；这里额外判断一次，让上层能区分
        “过期”与“从未记录过”，从而给出更明确的引用提示。
        """
        entries = self._load(path)
        best: ForwardIndexEntry | None = None
        expired_hit = False
        for key, value in entries.items():
            entry = _entry_from_value(
                str(key),
                value,
                now=now,
                ttl_s=self.ttl_s,
            )
            if entry is not None:
                if not targets.intersection(entry.ids):
                    continue
                if best is None or entry.recorded_at > best.recorded_at:
                    best = entry
                continue
            if not isinstance(value, Mapping):
                continue
            ids = _id_list(value.get("ids") or (key,))
            if not ids or not targets.intersection(ids):
                continue
            try:
                recorded_at = float(value.get("ts") or 0)
            except (TypeError, ValueError):
                recorded_at = 0.0
            if self.ttl_s > 0 and now - recorded_at > self.ttl_s:
                expired_hit = True
        return best, expired_hit

    def lookup_status(
        self,
        message_ids: Iterable[Any],
        scope: str,
        *,
        now: float | None = None,
        budget_s: float = FORWARD_INDEX_LOOKUP_BUDGET_S,
    ) -> tuple[ForwardIndexEntry | None, bool]:
        """同 :meth:`lookup`，但额外返回“是否只命中了过期条目”。"""
        ids = _id_list(message_ids)
        scope_text = _text(scope, 512)
        if not ids or not scope_text:
            return None, False
        targets = set(ids)
        moment = float(now if now is not None else self._clock())
        deadline = time.monotonic() + max(0.05, float(budget_s))
        expired_seen = False

        for root in self._roots():
            if time.monotonic() > deadline:
                break
            primary = self._path_for_root(root, scope_text)
            if primary is not None:
                hit, expired = self._lookup_file_status(primary, targets, now=moment)
                expired_seen = expired_seen or expired
                if hit is not None:
                    return hit, False
            try:
                candidates = [
                    path
                    for path in root.glob("*.json")
                    if path.is_file() and (primary is None or path != primary)
                ]
            except OSError:
                candidates = []
            candidates.sort(key=lambda path: _mtime(path), reverse=True)
            for path in candidates[:FORWARD_INDEX_MAX_SCOPES]:
                if time.monotonic() > deadline:
                    break
                hit, expired = self._lookup_file_status(path, targets, now=moment)
                expired_seen = expired_seen or expired
                if hit is not None:
                    return hit, False
        return None, expired_seen

    def lookup(
        self,
        message_ids: Iterable[Any],
        scope: str,
        *,
        now: float | None = None,
        budget_s: float = FORWARD_INDEX_LOOKUP_BUDGET_S,
    ) -> ForwardIndexEntry | None:
        """按候选消息 id 回查；先当前会话，再按文件 mtime 查其它会话。"""
        entry, _ = self.lookup_status(
            message_ids,
            scope,
            now=now,
            budget_s=budget_s,
        )
        return entry


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0
