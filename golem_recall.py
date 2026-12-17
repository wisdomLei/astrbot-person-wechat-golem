"""适配器自身的路径推导工具（不读取任何归档目录，也不做 LLM 提示词注入）。

本模块只负责：

* 推导会话 scope 的目录名（供自身转发索引使用）；
* 推导 ``wechat_golem`` 自己的 ``forward_records`` 目录（永远写自身数据目录）。

撤回事件由适配器按通用约定填充 ``raw_message["archive_event"]`` 数据并照常
投递；面向 AI 的撤回提示由消息归档等上层插件按平台中立约定自行处理，适配器
不保存内存上下文，也不向 LLM 请求注入任何撤回提示词。

约束：不写、不读其它插件目录；不要求任何其他插件已安装；不做网络访问。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

PLUGIN_NAME = "wechat_golem"


def _text(value: Any) -> str:
    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, (int, float)):
        return str(int(value)) if float(value).is_integer() else str(value)
    return ""


def _plugin_data_dir(plugin_name: str) -> Path | None:
    """推导本插件自己的插件数据目录，不主动创建目录。"""
    try:
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        return Path(get_astrbot_data_path()) / "plugin_data" / plugin_name
    except Exception:  # noqa: BLE001 - 宿主结构不同就尝试下一套推法
        pass
    try:
        from astrbot.api.star import StarTools

        return Path(StarTools.get_data_dir(plugin_name))
    except Exception:  # noqa: BLE001 - 未加载/无宿主环境时静默降级
        return None


def forward_records_root(plugin_data_dir: str | Path | None = None) -> Path | None:
    """返回 ``wechat_golem`` 自己的转发索引目录（不要求已存在）。

    永远位于本插件数据目录下 ``forward_records/``，不探测其它插件，也不读取
    其它插件目录里的旧索引。
    """
    base = Path(plugin_data_dir) if plugin_data_dir is not None else _plugin_data_dir(PLUGIN_NAME)
    if base is None:
        return None
    return base / "forward_records"


def scope_dir_name(scope: str) -> str | None:
    """``unified_msg_origin`` -> 目录名（UTF-8 hex）。"""
    text = _text(scope)
    if not text:
        return None
    return text.encode("utf-8").hex()
