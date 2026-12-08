"""插件入口必须能被 AstrBot 用 (context, config) 构造。

AstrBot 在构造失败时会捕获 TypeError，再退回「只传 context」重试，
真正的报错因此常被 ``missing 1 required positional argument: 'config'`` 掩盖。
这里直接按加载器的真实调用方式实例化一次，提前暴露签名或字段问题。
"""

import json
from pathlib import Path

from astrbot.core.config.astrbot_config import AstrBotConfig

from data.plugins.astrbot_plugin_parser.main import ParserPlugin

PLUGIN_DIR = Path(__file__).resolve().parents[1]


class _StubContext:
    """只实现构造阶段会用到的方法，避免依赖完整的 AstrBot 运行时。"""

    def get_config(self) -> dict:
        return {"admins_id": [], "timezone": "Asia/Shanghai"}

    def register_web_api(self, *args, **kwargs) -> None:
        return None


def _build_config(tmp_path: Path) -> AstrBotConfig:
    schema = json.loads(
        (PLUGIN_DIR / "_conf_schema.json").read_text(encoding="utf-8-sig")
    )
    return AstrBotConfig(config_path=str(tmp_path / "config.json"), schema=schema)


def test_plugin_constructs_with_context_and_config(tmp_path: Path):
    plugin = ParserPlugin(context=_StubContext(), config=_build_config(tmp_path))

    assert plugin.cfg.send.quality_prompt_timeout
    assert plugin.cfg.parser.enabled_platforms()
    # 翻译依赖的上下文必须真的传进 service，而不是被 getattr 吞成 None
    assert plugin.service._context is plugin.context
