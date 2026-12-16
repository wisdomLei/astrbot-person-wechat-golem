"""撤回/引用转发原文反查：优先只读 ``message_archive`` 归档，回退旧副本。

撤回通知只带 ``newmsgid``，没有正文。``message_archive`` 会把每条入站消息写进::

    <message_archive 数据目录>/messages/<hex(scope)>/<YYYY-MM-DD>.jsonl

（旧版本由 ``memory_person`` 自采，路径为
``<memory_person 数据目录>/memory/messages/...``；未迁移时继续兼容回退）。

每行的 ``message_id`` 就是平台消息 ID（适配器侧 ``new_id or core_id``），
正好等于撤回通知里的 ``newmsgid``。本模块按这个 ID 反查原消息，供撤回事件
附上 ``recalled_*`` 字段。

约束：

* 只读，不写、不迁移、不新增第二份消息存储；
* 归档插件未安装、未启用、目录不存在、文件损坏、权限不足或配置损坏时一律
  返回 ``None``，绝不让撤回/引用回查失败，也不会替未安装的插件创建目录；
* 先扫当前会话近几天，再按需扫其他会话近一天，并有文件数/行数/字节/耗时上限。
"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping

ARCHIVE_PLUGIN_NAME = "message_archive"
"""全量消息归档插件名。"""

MEMORY_PLUGIN_NAME = "memory_person"
"""旧消息副本所属插件名（兼容回退）。"""

RECALL_TEXT_LIMIT = 500
"""反查到原文后保留的最大字符数。"""

PRIMARY_SCOPE_DAYS = 3
"""当前会话回看的自然日数（今天、昨天、前天）。"""

OTHER_SCOPE_DAYS = 2
"""跨会话回退时每个会话回看的自然日数（约一天，跨日时多扫一天）。"""

MAX_FILES = 32
"""一次反查最多打开的文件数（含当前会话与跨会话回退）。"""

MAX_OTHER_SCOPES = 24
"""跨会话回退最多检查的会话目录数。"""

MAX_FILE_BYTES = 8 * 1024 * 1024
"""单个 JSONL 文件的大小上限；更大的文件直接跳过。"""

MAX_LINES_PER_FILE = 50_000
"""单个 JSONL 文件最多读取的行数。"""

LOOKUP_TIME_BUDGET_S = 1.0
"""一次反查的总耗时上限（秒）。"""

RECALL_SOURCE = "memory_person"
"""旧 memory_person 副本命中时的来源标记。"""

ARCHIVE_SOURCE = "message_archive"
"""message_archive 归档命中时的来源标记。"""

RECALL_CONTEXT_TTL_S = 30 * 60
"""撤回通知注入 LLM 请求的保留时长（秒）。"""

RECALL_CONTEXT_MAX_ITEMS = 5
"""每个会话最多保留并注入的撤回通知条数。"""

RECALL_CONTEXT_MAX_SESSIONS = 256
"""内存中最多保留的会话数，防止长期运行无限增长。"""

RECALL_CONTEXT_BLOCK_START = "<recent_message_recalls>"
"""注入 system prompt 的撤回上下文块起始标记，也用于幂等判断。"""

RECALL_CONTEXT_BLOCK_END = "</recent_message_recalls>"


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    return ""


def _plugin_data_dir(plugin_name: str) -> Path | None:
    """推导某插件的插件数据目录，且不主动创建目录。"""
    try:
        # 优先用 AstrBot 的数据根推导，避免 StarTools.get_data_dir 顺手建目录。
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "plugin_data" / plugin_name
    except Exception:  # noqa: BLE001 - 宿主结构不同就尝试下一套推法
        pass
    try:
        # 旧宿主的 StarTools.get_data_dir 会顺手 mkdir。这里只借它定位
        # plugin_data 根（用本插件自己的目录，最多建自己的目录），
        # 再拼出其它插件名，绝不替未安装的 message_archive /
        # memory_person 创建目录。
        from astrbot.api.star import StarTools

        own_data = Path(StarTools.get_data_dir("wechat_golem"))
        return own_data.parent / plugin_name
    except Exception:  # noqa: BLE001 - 未安装/未加载时静默降级
        return None


def _is_dir(path: Path | None) -> bool:
    if path is None:
        return False
    try:
        return path.is_dir()
    except OSError:
        return False


def _memory_plugin_data_dir() -> Path | None:
    """推导旧 ``memory_person`` 的插件数据目录，且不主动创建目录。"""
    return _plugin_data_dir(MEMORY_PLUGIN_NAME)


def _read_plugin_config(plugin_data: Path, plugin_name: str) -> dict[str, Any]:
    """读取插件配置；读不到就返回空字典。

    配置路径遵循 AstrBot 的约定：``data/config/<插件名>_config.json``。
    ``plugin_data`` 是 ``data/plugin_data/<插件名>``，因此上两级是 ``data``。
    """
    config_path = (
        plugin_data.parent.parent
        / "config"
        / f"{plugin_name}_config.json"
    )
    try:
        value = json.loads(config_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, RecursionError):
        return {}
    return value if isinstance(value, dict) else {}


def _read_memory_config(plugin_data: Path) -> dict[str, Any]:
    """读取旧 ``memory_person`` 的插件配置；读不到就返回空字典。"""
    return _read_plugin_config(plugin_data, MEMORY_PLUGIN_NAME)


def _resolve_plugin_path(plugin_data: Path, raw: str) -> Path:
    path = Path(raw)
    return path if path.is_absolute() else plugin_data / path


def archive_data_root() -> Path | None:
    """推导 message_archive 数据根目录（不要求目录已存在）。

    默认 ``<message_archive 插件数据目录>``；若归档插件配置了 ``data_dir``，
    则使用该目录（相对路径按插件数据目录解析）。
    """
    plugin_data = _plugin_data_dir(ARCHIVE_PLUGIN_NAME)
    if plugin_data is None:
        return None
    config = _read_plugin_config(plugin_data, ARCHIVE_PLUGIN_NAME)
    raw_data = _text(config.get("data_dir"))
    if raw_data:
        return _resolve_plugin_path(plugin_data, raw_data)
    return plugin_data


def archive_messages_root() -> Path | None:
    """返回存在的 message_archive 归档根目录；不可用时返回 ``None``。

    默认 ``<message_archive 插件数据目录>/messages``；若归档插件配置了
    ``data_dir``，则使用其下 ``messages/``（相对路径按插件数据目录解析）。
    """
    plugin_data = _plugin_data_dir(ARCHIVE_PLUGIN_NAME)
    if plugin_data is None:
        return None
    config = _read_plugin_config(plugin_data, ARCHIVE_PLUGIN_NAME)
    candidates: list[Path] = []
    raw_data = _text(config.get("data_dir"))
    if raw_data:
        base = _resolve_plugin_path(plugin_data, raw_data)
        candidates.append(base / "messages")
    candidates.append(plugin_data / "messages")
    candidates.append(plugin_data / "memory" / "messages")
    for candidate in candidates:
        if _is_dir(candidate):
            return candidate
    return None


def archive_forward_records_root() -> Path | None:
    """返回可用的归档侧转发索引目录 ``<message_archive data_dir>/forward_records``。

    只有能判断 ``message_archive`` 已安装时才返回归档目录：

    * ``<data>/plugin_data/message_archive`` 插件数据目录存在；
    * 或归档配置里的 ``data_dir`` 指向的目录已经存在。

    未安装/未初始化时返回 ``None``，调用方应改用适配器自己的
    ``plugin_data/wechat_golem/forward_records``，避免替一个没装的插件
    建出空的 ``plugin_data/message_archive/`` 目录。
    """
    plugin_data = _plugin_data_dir(ARCHIVE_PLUGIN_NAME)
    if plugin_data is None:
        return None
    root = archive_data_root()
    if root is None:
        return None
    if _is_dir(plugin_data) or _is_dir(root):
        return root / "forward_records"
    return None


def legacy_forward_records_root() -> Path | None:
    """旧 ``wechat_golem`` 转发索引目录（不要求已存在）。"""
    plugin_data = _plugin_data_dir("wechat_golem")
    return plugin_data / "forward_records" if plugin_data is not None else None


def memory_messages_root() -> Path | None:
    """返回存在的旧 ``memory_person`` 消息副本根目录；不存在时返回 ``None``。

    优先级与 ``memory_person`` 的 ``load_settings`` 对齐：

    1. 配置里的 ``messages_dir``（相对路径按插件数据目录解析）；
    2. 配置里的 ``data_dir`` + ``/messages``；
    3. 默认 ``<插件数据目录>/memory/messages``；
    4. 兼容 ``<插件数据目录>/messages``（部分部署/文档里的简写位置）。
    """
    plugin_data = _memory_plugin_data_dir()
    if plugin_data is None:
        return None

    config = _read_memory_config(plugin_data)
    candidates: list[Path] = []
    raw_messages = _text(config.get("messages_dir"))
    if raw_messages:
        candidates.append(_resolve_plugin_path(plugin_data, raw_messages))
    else:
        raw_data = _text(config.get("data_dir"))
        base = (
            _resolve_plugin_path(plugin_data, raw_data)
            if raw_data
            else plugin_data / "memory"
        )
        candidates.append(base / "messages")
    candidates.append(plugin_data / "memory" / "messages")
    candidates.append(plugin_data / "messages")

    for candidate in candidates:
        if _is_dir(candidate):
            return candidate
    return None


def _same_path(left: Path, right: Path) -> bool:
    try:
        return left.resolve() == right.resolve()
    except (OSError, RuntimeError):
        return left == right


def message_roots() -> list[tuple[str, Path]]:
    """返回按优先级排列的只读消息根目录 ``[(source, path), ...]``。

    message_archive 归档优先；旧 memory_person 副本仅作兼容回退。
    两个插件都没装/目录都不存在时返回空列表。
    """
    roots: list[tuple[str, Path]] = []
    archive_root = archive_messages_root()
    if archive_root is not None:
        roots.append((ARCHIVE_SOURCE, archive_root))
    memory_root = memory_messages_root()
    if memory_root is not None and (
        archive_root is None or not _same_path(memory_root, archive_root)
    ):
        roots.append((RECALL_SOURCE, memory_root))
    return roots


def scope_dir_name(scope: str) -> str | None:
    """``unified_msg_origin`` -> 归档目录名（UTF-8 hex）。"""
    text = _text(scope)
    if not text:
        return None
    return text.encode("utf-8").hex()


def _local_days(now: datetime | None, count: int) -> list[str]:
    moment = now or datetime.now()
    try:
        moment = moment.astimezone()
    except (OSError, ValueError, OverflowError):
        pass
    today = moment.date()
    return [
        (today - timedelta(days=offset)).isoformat()
        for offset in range(max(0, count))
    ]


def _iter_records(path: Path, deadline: float) -> Iterator[Mapping[str, Any]]:
    """逐行读 JSONL；坏行、空行、非对象行、读失败都直接跳过。"""
    try:
        if path.stat().st_size > MAX_FILE_BYTES:
            return
        handle = path.open("r", encoding="utf-8", errors="replace")
    except OSError:
        return

    try:
        with handle:
            for index, line in enumerate(handle, 1):
                if index > MAX_LINES_PER_FILE:
                    break
                if index % 1024 == 0 and time.monotonic() > deadline:
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except (TypeError, ValueError, RecursionError):
                    continue
                if isinstance(record, dict):
                    yield record
    except OSError:
        # 读盘中途出错（权限变化、设备断开等）按文件剩余内容不可读处理。
        return


def _normalize_target_ids(target_ids: str | Sequence[str]) -> tuple[str, ...]:
    if isinstance(target_ids, str):
        raw: Sequence[Any] = (target_ids,)
    elif isinstance(target_ids, Sequence):
        raw = target_ids
    else:
        raw = (target_ids,)
    result: list[str] = []
    for item in raw:
        text = _text(item)
        if text and text not in result:
            result.append(text)
    return tuple(result)


def _match_file(
    path: Path,
    target_ids: tuple[str, ...],
    deadline: float,
) -> Mapping[str, Any] | None:
    targets = set(target_ids)
    for record in _iter_records(path, deadline):
        if _text(record.get("message_id")) not in targets:
            continue
        if _text(record.get("text")):
            return record
    return None


def _origin_from(record: Mapping[str, Any], *, source: str = RECALL_SOURCE) -> dict[str, str]:
    text = _text(record.get("text"))
    if len(text) > RECALL_TEXT_LIMIT:
        text = text[:RECALL_TEXT_LIMIT]
    kinds = record.get("types")
    message_type = ""
    if isinstance(kinds, (list, tuple)):
        message_type = next(
            (kind for item in kinds if (kind := _text(item))),
            "",
        )
    else:
        message_type = _text(kinds)
    return {
        "recalled_text": text,
        "recalled_sender_id": _text(record.get("sender_id")),
        "recalled_sender_name": _text(record.get("sender_name")),
        "recalled_message_type": message_type or "text",
        "recalled_at": _text(record.get("at")),
        "recalled_source": source,
    }


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


def _lookup_record_with_source(
    target_ids: str | Sequence[str],
    scope: str,
    *,
    root: str | Path | None = None,
    now: datetime | None = None,
    budget_s: float = LOOKUP_TIME_BUDGET_S,
    source: str | None = None,
) -> tuple[Mapping[str, Any], str] | None:
    """在归档（优先）与旧副本里查记录，返回 ``(record, source)``。"""
    targets = _normalize_target_ids(target_ids)
    if not targets:
        return None

    if root is not None:
        try:
            roots = [(source or RECALL_SOURCE, Path(root))]
        except (TypeError, ValueError):
            return None
    else:
        try:
            roots = message_roots()
        except Exception:  # noqa: BLE001 - 宿主路径推导异常时按不可用降级
            roots = []
    if not roots:
        return None

    deadline = time.monotonic() + max(0.05, float(budget_s))
    seen: set[Path] = set()
    files_opened = 0

    def scan(directory: Path, days: list[str]) -> Mapping[str, Any] | None:
        nonlocal files_opened
        for day in days:
            if files_opened >= MAX_FILES or time.monotonic() > deadline:
                return None
            path = directory / f"{day}.jsonl"
            try:
                if path in seen or not path.is_file():
                    continue
            except OSError:
                continue
            seen.add(path)
            files_opened += 1
            try:
                record = _match_file(path, targets, deadline)
            except OSError:
                record = None
            if record is not None:
                return record
        return None

    primary = scope_dir_name(scope)
    for root_source, store_root in roots:
        if files_opened >= MAX_FILES or time.monotonic() > deadline:
            break
        if primary:
            found = scan(store_root / primary, _local_days(now, PRIMARY_SCOPE_DAYS))
            if found is not None:
                return found, root_source

        try:
            directories = [
                item
                for item in store_root.iterdir()
                if item.is_dir() and item.name != primary
            ]
        except OSError:
            directories = []

        directories.sort(key=_mtime, reverse=True)
        for directory in directories[:MAX_OTHER_SCOPES]:
            if files_opened >= MAX_FILES or time.monotonic() > deadline:
                break
            found = scan(directory, _local_days(now, OTHER_SCOPE_DAYS))
            if found is not None:
                return found, root_source
    return None


def lookup_message_record(
    target_ids: str | Sequence[str],
    scope: str,
    *,
    root: str | Path | None = None,
    now: datetime | None = None,
    budget_s: float = LOOKUP_TIME_BUDGET_S,
) -> Mapping[str, Any] | None:
    """按平台消息 ID 在消息归档（或指定目录）里查原始记录。

    ``target_ids`` 可以是单个 id，也可以是按优先级排列的候选 id 列表
    （例如引用里的 ``svrid`` / ``newid`` / ``new_id``）；一次扫描同时匹配
    所有候选。``root`` 省略时依次查 message_archive 与旧 memory_person 副本。
    """
    found = _lookup_record_with_source(
        target_ids,
        scope,
        root=root,
        now=now,
        budget_s=budget_s,
    )
    return found[0] if found is not None else None


def lookup_recalled_message(
    target_id: str,
    scope: str,
    *,
    root: str | Path | None = None,
    now: datetime | None = None,
    budget_s: float = LOOKUP_TIME_BUDGET_S,
    source: str | None = None,
) -> dict[str, str] | None:
    """按 ``newmsgid`` 在消息归档里查原消息（回退旧 memory_person 副本）。

    ``root`` 仅用于测试；生产环境传 ``None``，由 :func:`message_roots`
    自动推导归档与旧副本目录。命中返回 ``recalled_*`` 字段字典，
    未命中/不可用返回 ``None``。
    """
    found = _lookup_record_with_source(
        target_id,
        scope,
        root=root,
        now=now,
        budget_s=budget_s,
        source=source,
    )
    if found is None:
        return None
    record, resolved_source = found
    return _origin_from(record, source=resolved_source)


# ------------------------------------------------------------ 撤回上下文


def _format_epoch(value: Any) -> str:
    try:
        stamp = float(value)
    except (TypeError, ValueError):
        return ""
    if stamp <= 0:
        return ""
    try:
        return datetime.fromtimestamp(stamp).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _context_entry(
    marker: Mapping[str, Any],
    *,
    timestamp: Any,
    recorded_at: float,
) -> dict[str, Any]:
    raw_text = _text(marker.get("recalled_text"))
    if len(raw_text) > RECALL_TEXT_LIMIT:
        raw_text = raw_text[:RECALL_TEXT_LIMIT]
    notice_text = _text(marker.get("text"))
    if len(notice_text) > 200:
        notice_text = notice_text[:200]
    stamp = timestamp if timestamp not in (None, "") else marker.get("timestamp")
    try:
        stamp_int = int(float(stamp or 0))
    except (TypeError, ValueError):
        stamp_int = 0
    if stamp_int > 1_000_000_000_000:
        stamp_int //= 1000
    return {
        "target_message_id": _text(marker.get("target_message_id")),
        "operator_id": _text(marker.get("operator_id")),
        "operator_name": _text(marker.get("operator_name")),
        "author_id": _text(marker.get("author_id")),
        "author_name": _text(marker.get("author_name")),
        "notice_text": notice_text,
        "member_revoke": bool(marker.get("member_revoke", False)),
        "recalled_text": raw_text,
        "recalled_sender_id": _text(marker.get("recalled_sender_id")),
        "recalled_sender_name": _text(marker.get("recalled_sender_name")),
        "recalled_message_type": _text(marker.get("recalled_message_type")),
        "recalled_at": _text(marker.get("recalled_at")),
        "recalled_source": _text(marker.get("recalled_source")) or "miss",
        "timestamp": stamp_int,
        "recorded_at": recorded_at,
    }


def _format_recall_entry(entry: Mapping[str, Any]) -> str:
    parts: list[str] = []
    when = _format_epoch(entry.get("timestamp"))
    if when:
        parts.append(when)
    operator = _text(entry.get("operator_name")) or _text(
        entry.get("operator_id")
    )
    parts.append(f"操作者：{operator or '未知'}")
    author = _text(entry.get("author_name")) or _text(
        entry.get("recalled_sender_name")
    )
    author_id = _text(entry.get("author_id")) or _text(
        entry.get("recalled_sender_id")
    )
    if author and author != operator:
        parts.append(f"原作者：{author}")
    elif (
        not author
        and not entry.get("member_revoke")
        and author_id
        and author_id != operator
    ):
        parts.append(f"原作者：{author_id}")

    recalled = _text(entry.get("recalled_text"))
    if recalled:
        recalled = recalled.replace("\r\n", "\n").replace("\r", "\n")
        recalled = recalled.replace("\n", "\n  ")
        parts.append(f"被撤回原文：「{recalled}」")
    else:
        notice = _text(entry.get("notice_text"))
        hint = f"撤回提示：「{notice}」，" if notice else ""
        parts.append(f"{hint}原文未找到（消息归档未命中或不可用）")
    return "- " + "；".join(parts)


class RecallContextStore:
    """按会话保存最近的撤回通知，供后续 LLM 请求注入上下文。

    只在内存中保留有限的近期通知（默认 30 分钟、每会话 5 条、最多 256 个
    会话）；消息原文仍来自 :func:`lookup_message_record` 对 message_archive
    归档（及旧 memory_person 副本回退）的只读反查，这里不会另建持久化消息存储。
    """

    def __init__(
        self,
        *,
        ttl_s: int = RECALL_CONTEXT_TTL_S,
        max_items: int = RECALL_CONTEXT_MAX_ITEMS,
        max_sessions: int = RECALL_CONTEXT_MAX_SESSIONS,
        clock: Any = None,
    ) -> None:
        self.ttl_s = max(0, int(ttl_s))
        self.max_items = max(1, int(max_items))
        self.max_sessions = max(1, int(max_sessions))
        self._clock = clock or time.time
        self._sessions: OrderedDict[str, list[dict[str, Any]]] = OrderedDict()

    def _now(self, now: float | None) -> float:
        if now is not None:
            return float(now)
        return float(self._clock())

    def _prune_entries(
        self,
        entries: list[dict[str, Any]],
        moment: float,
    ) -> None:
        if self.ttl_s <= 0:
            entries.clear()
            return
        entries[:] = [
            entry
            for entry in entries
            if moment - float(entry.get("recorded_at") or 0) <= self.ttl_s
        ]

    def record(
        self,
        session: str,
        marker: Mapping[str, Any],
        *,
        timestamp: Any = None,
        now: float | None = None,
    ) -> None:
        key = _text(session)
        if not key or not isinstance(marker, Mapping):
            return
        moment = self._now(now)
        entry = _context_entry(marker, timestamp=timestamp, recorded_at=moment)
        entries = self._sessions.get(key)
        if entries is None:
            entries = []
            self._sessions[key] = entries
        else:
            self._sessions.move_to_end(key)
        target = entry.get("target_message_id")
        if target:
            entries[:] = [
                item
                for item in entries
                if item.get("target_message_id") != target
            ]
        entries.append(entry)
        if len(entries) > self.max_items:
            del entries[: len(entries) - self.max_items]
        while len(self._sessions) > self.max_sessions:
            self._sessions.popitem(last=False)

    def recent(
        self,
        session: str,
        *,
        now: float | None = None,
    ) -> list[dict[str, Any]]:
        key = _text(session)
        if not key:
            return []
        entries = self._sessions.get(key)
        if entries is None:
            return []
        moment = self._now(now)
        self._prune_entries(entries, moment)
        if not entries:
            self._sessions.pop(key, None)
            return []
        self._sessions.move_to_end(key)
        return [dict(entry) for entry in entries]

    def format_block(
        self,
        session: str,
        *,
        now: float | None = None,
    ) -> str:
        entries = self.recent(session, now=now)
        if not entries:
            return ""
        minutes = max(1, int(round(self.ttl_s / 60)))
        lines = [
            RECALL_CONTEXT_BLOCK_START,
            (
                f"以下为本会话最近 {minutes} 分钟内的微信消息撤回记录"
                "（原文来自消息归档，可用于回答“刚才撤回了什么”）："
            ),
            *(_format_recall_entry(entry) for entry in entries),
            RECALL_CONTEXT_BLOCK_END,
        ]
        return "\n".join(lines)

    def clear(self, session: str | None = None) -> None:
        if session is None:
            self._sessions.clear()
            return
        self._sessions.pop(_text(session), None)


_DEFAULT_RECALL_STORE = RecallContextStore()


def default_recall_store() -> RecallContextStore:
    """返回模块级默认撤回上下文存储（适配器写入，插件读取）。"""
    return _DEFAULT_RECALL_STORE


def record_recall_notice(
    session: str,
    marker: Mapping[str, Any],
    *,
    timestamp: Any = None,
    now: float | None = None,
    store: RecallContextStore | None = None,
) -> None:
    """把一次撤回通知记到会话上下文，供后续 LLM 请求读取。"""
    (store or _DEFAULT_RECALL_STORE).record(
        session,
        marker,
        timestamp=timestamp,
        now=now,
    )


def recent_recall_notices(
    session: str,
    *,
    now: float | None = None,
    store: RecallContextStore | None = None,
) -> list[dict[str, Any]]:
    """返回某会话 TTL 内最近的撤回通知（按时间从旧到新）。"""
    return (store or _DEFAULT_RECALL_STORE).recent(session, now=now)


def format_recent_recall_block(
    session: str,
    *,
    now: float | None = None,
    store: RecallContextStore | None = None,
) -> str:
    """生成要追加到 LLM 请求的撤回上下文块；没有可注入内容时返回空串。"""
    return (store or _DEFAULT_RECALL_STORE).format_block(session, now=now)


def inject_recent_recalls_into_request(
    req: Any,
    session: str,
    *,
    now: float | None = None,
    store: RecallContextStore | None = None,
) -> bool:
    """把当前会话的近期撤回块追加到 ``req.system_prompt`` 末尾。

    返回是否真的追加了内容。同一个请求已经带有注入块时不会重复追加。
    """
    block = format_recent_recall_block(session, now=now, store=store)
    if not block:
        return False
    current = getattr(req, "system_prompt", "") or ""
    if RECALL_CONTEXT_BLOCK_START in current:
        return False
    if current.strip():
        setattr(req, "system_prompt", f"{current.rstrip()}\n\n{block}")
    else:
        setattr(req, "system_prompt", block)
    return True
