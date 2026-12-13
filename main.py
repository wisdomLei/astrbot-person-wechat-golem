"""微信（Golem）AstrBot 插件入口。

插件本身不注册任何命令，只在初始化时导入平台适配器模块，让
``@register_platform_adapter("wechat_golem", ...)`` 完成注册。
真正生效的配置在 WebUI 的「平台」页（由适配器的 config_metadata 渲染）。
"""

from __future__ import annotations

from astrbot.api import AstrBotConfig, logger
from astrbot.api.star import Context, Star


class WechatGolemPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None) -> None:
        super().__init__(context)
        self.config = config
        # 装饰器在导入时注册平台适配器。
        from .golem_adapter import GolemPlatformAdapter  # noqa: F401

        logger.info("wechat_golem: platform adapter registered.")
