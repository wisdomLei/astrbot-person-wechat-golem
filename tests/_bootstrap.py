"""测试引导：让单测在两种目录布局下都能按 ``plugins.wechat_golem`` 导入。

- AstrBot 里插件位于 ``<仓库>/plugins/wechat_golem``，包路径天然可用；
- 独立插件仓库（本仓库）根目录就是插件目录，这里为它注册一个
  ``plugins.wechat_golem`` 包别名，指向仓库根目录。

所有测试数据都由 FakeClient / 临时目录构造，不访问网络。
"""

from __future__ import annotations

import sys
import types
from pathlib import Path

PLUGIN_ROOT = Path(__file__).resolve().parents[1]


def ensure_plugin_importable() -> Path:
    if str(PLUGIN_ROOT) not in sys.path:
        sys.path.insert(0, str(PLUGIN_ROOT))
    try:
        import plugins.wechat_golem  # noqa: F401
    except Exception:
        plugins_pkg = sys.modules.get("plugins")
        if plugins_pkg is None:
            plugins_pkg = types.ModuleType("plugins")
            plugins_pkg.__path__ = []
            sys.modules["plugins"] = plugins_pkg
        pkg = types.ModuleType("plugins.wechat_golem")
        pkg.__path__ = [str(PLUGIN_ROOT)]
        pkg.__package__ = "plugins.wechat_golem"
        sys.modules["plugins.wechat_golem"] = pkg
        setattr(plugins_pkg, "wechat_golem", pkg)
    return PLUGIN_ROOT
