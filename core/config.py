"""Load and expose the plugin's configuration."""

from __future__ import annotations

import json
import zoneinfo
from collections.abc import Mapping, MutableMapping
from pathlib import Path
from types import MappingProxyType
from typing import Any, get_type_hints

from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.star.context import Context
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
    get_astrbot_temp_path,
)

_FLAT_GROUP_KEYS: dict[str, tuple[str, ...]] = {
    "send": (
        "single_heavy_render_card",
        "render_card",
        "forward_threshold",
        "audio_to_file",
        "show_download_fail_tip",
        "quality_prompt_timeout",
        "card_text_limit",
    ),
    "rules": (
        "whitelist",
        "blacklist",
        "arbiter",
        "require_at_in_group",
        "enable_reply_parse",
        "debounce_interval",
        "source_max_size",
        "source_max_minute",
    ),
    "network": (
        "common_timeout",
        "download_timeout",
        "download_retry_times",
        "proxy",
    ),
}
"""v1.x 的扁平配置键，按 v2 的分组归位。"""

_PARITY_LIMIT_PLATFORMS = ("zhihu", "pixiv")
"""已取消独立字数上限、统一跟随 `send.card_text_limit` 的平台。

知乎原来是单独可调的，升级后这个残留字段仍会盖住全局设置，
因此要在加载时清掉，否则用户在面板上改全局值对知乎不起作用。
"""


def ensure_search_defaults(config: MutableMapping[str, Any]) -> bool:
    """补齐 v2.1.3 新增的 search 分组。

    旧配置里没有这一组，而候选渲染器与选择等待在构造期就会读取，
    缺了会抛 TypeError 直接导致插件加载失败。

    Returns:
        是否真的补写了这一组。
    """
    if isinstance(config.get("search"), MutableMapping):
        return False
    config["search"] = {
        "result_limit": 18,
        "cards_per_row": 3,
        "timeout": 60,
        "recall_results": True,
    }
    return True


def migrate_flat_config(config: MutableMapping[str, Any]) -> list[str]:
    """把 v1.x 的扁平配置搬进 v2 的 rules / send / network 三组。

    旧配置直接升级时这三组不存在，开关会退回默认值——最明显的是
    `single_heavy_render_card` 丢失后卡片默认关闭。这里按组补齐，
    已存在的组保持原样（不覆盖用户在新版里的设置）。

    Returns:
        实际迁移过的组名。
    """
    migrated: list[str] = []
    for group, keys in _FLAT_GROUP_KEYS.items():
        if isinstance(config.get(group), MutableMapping):
            continue
        bucket: dict[str, Any] = {}
        for key in keys:
            if key in config:
                bucket[key] = config.pop(key)
        legacy = bucket.pop("single_heavy_render_card", None)
        if legacy is not None:
            bucket.setdefault("render_card", legacy)
        if bucket:
            config[group] = bucket
            migrated.append(group)
    return migrated


def drop_retired_platform_limits(template: list[dict[str, Any]]) -> list[str]:
    """Remove per-platform card limits that now follow the global setting.

    Args:
        template: Parser template entries as stored in the plugin config.

    Returns:
        Names of the platforms whose stale limit was removed.
    """
    dropped: list[str] = []
    for item in template:
        name = item.get("__template_key")
        if name in _PARITY_LIMIT_PLATFORMS and "card_text_limit" in item:
            item.pop("card_text_limit", None)
            dropped.append(name)
    return dropped


class ConfigNode:
    _SCHEMA_CACHE: dict[type, dict[str, type]] = {}
    _FIELDS_CACHE: dict[type, set[str]] = {}
    # 子类可关闭「缺字段」警告（解析器条目按平台只带部分字段，属正常情况）
    _warn_missing = True

    @classmethod
    def _schema(cls) -> dict[str, type]:
        return cls._SCHEMA_CACHE.setdefault(cls, get_type_hints(cls))

    @classmethod
    def _fields(cls) -> set[str]:
        return cls._FIELDS_CACHE.setdefault(
            cls,
            {key for key in cls._schema() if not key.startswith("_")},
        )

    def __init__(self, data: MutableMapping[str, Any]):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_children", {})
        for key in self._fields():
            if key not in data and self._warn_missing:
                logger.warning(f"[{self.__class__.__name__}] miss key: {key}")

    def __getattr__(self, key: str) -> Any:
        if key not in self._fields():
            raise AttributeError(key)

        value = self._data.get(key)
        field_type = self._schema()[key]
        if isinstance(field_type, type) and issubclass(field_type, ConfigNode):
            children: dict[str, ConfigNode] = self.__dict__["_children"]
            if key not in children:
                if not isinstance(value, MutableMapping):
                    raise TypeError(
                        f"[{self.__class__.__name__}] "
                        f"key {key} requires a mapping, got {type(value).__name__}"
                    )
                children[key] = field_type(value)
            return children[key]
        return value

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._fields():
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> Mapping[str, Any]:
        return MappingProxyType(self._data)

    def save_config(self) -> None:
        if not isinstance(self._data, AstrBotConfig):
            raise RuntimeError(
                f"{self.__class__.__name__}.save_config() requires AstrBotConfig"
            )
        self._data.save_config()


class ConfigNodeContainer:
    def __init__(
        self,
        nodes: list[dict[str, Any]],
        item_cls: type[ConfigNode],
        key_name="__template_key",
    ):
        self._nodes: dict[str, ConfigNode] = {}
        for node in nodes:
            key = node.get(key_name)
            if not key:
                logger.warning(f"[node] miss {key_name},skipped")
                continue
            if key in self._nodes:
                logger.warning(f"[node] {key} duplicated, covered")
            self._nodes[key] = item_cls(node)

    def __getattr__(self, name: str) -> ConfigNode:
        if name in self._nodes:
            return self._nodes[name]
        raise AttributeError(name)

    def __iter__(self):
        return iter(self._nodes.values())

    def keys(self):
        return self._nodes.keys()

    def items(self):
        return self._nodes.items()


class ParserItem(ConfigNode):
    _warn_missing = False

    __template_key: str
    enable: bool
    use_proxy: bool
    cookies: str | None
    show_body_text: bool | None
    use_original_image: bool | None
    mixed_layout: bool | None
    show_work_content: bool | None
    text_max_length: int | None
    video_send_mode: str | None
    video_codec_list: list | None
    video_quality: str | None
    video_codec: str | None
    video_format: str | None
    block_pcdn: bool | None
    card_text_limit: int | None
    metube_url: str | None
    wait_timeout: int | None
    delete_after_fetch: bool | None
    nsfw: str | None
    max_page: int | None
    image_send_mode: str | None
    send_blue_links: bool | None
    search_count: int | None
    quality: str | None
    ask_quality: bool | None
    enable_translate: bool | None
    allow_r18: bool | None

    @property
    def name(self) -> str:
        return self._data.get("__template_key")


class ParserConfig(ConfigNodeContainer):
    acfun: ParserItem
    allcpp: ParserItem
    bilibili: ParserItem
    douyin: ParserItem
    instagram: ParserItem
    kuaishou: ParserItem
    metube: ParserItem
    nga: ParserItem
    pixiv: ParserItem
    qqmusic: ParserItem
    ncm: ParserItem
    tiktok: ParserItem
    weibo: ParserItem
    x: ParserItem
    xiaoheihe: ParserItem
    zhihu: ParserItem
    xiaohongshu: ParserItem
    youtube: ParserItem
    shipinhao: ParserItem
    qzone: ParserItem

    def __init__(self, nodes: list[dict[str, Any]]):
        super().__init__(nodes, item_cls=ParserItem)

    def platforms(self) -> list[str]:
        return list(self._nodes.keys())

    def enabled_platforms(self) -> list[str]:
        return [k for k, v in self._nodes.items() if getattr(v, "enable", True)]


class ParseRules(ConfigNode):
    """Configure when parsing runs and which media it accepts."""

    whitelist: list[str]
    blacklist: list[str]

    arbiter: bool
    require_at_in_group: bool
    enable_reply_parse: bool
    debounce_interval: int

    source_max_size: int
    source_max_minute: int


class SearchConfig(ConfigNode):
    """Configure candidate search and selection behavior."""

    result_limit: int
    cards_per_row: int
    timeout: int
    recall_results: bool


class SendConfig(ConfigNode):
    """Configure how parsed media is sent to chat."""

    render_card: bool
    forward_threshold: int
    audio_to_file: bool
    show_download_fail_tip: bool
    quality_prompt_timeout: int
    card_text_limit: int


class NetworkConfig(ConfigNode):
    """Configure request timeouts, retries, and the proxy address."""

    common_timeout: int
    download_timeout: int
    download_retry_times: int
    proxy: str


class PluginConfig(ConfigNode):
    rules: ParseRules
    search: SearchConfig
    send: SendConfig
    network: NetworkConfig

    parsers_template: list[dict[str, Any]]

    _plugin_name = "astrbot_plugin_parser"

    def __init__(self, config: AstrBotConfig, context: Context):
        # v1.x 的扁平配置先归位，否则 send.render_card 等开关会退回默认值
        if migrated := migrate_flat_config(config):
            logger.info(f"[parser] 已迁移旧版配置分组: {', '.join(migrated)}")
        send_config = config.get("send")
        if isinstance(send_config, MutableMapping):
            legacy_render_card = send_config.pop("single_heavy_render_card", None)
            if legacy_render_card is not None and "render_card" not in send_config:
                send_config["render_card"] = legacy_render_card
        search_added = ensure_search_defaults(config)
        if search_added:
            logger.info("[parser] 已补齐缺失的 search 搜索配置分组")
        super().__init__(config)
        self.context = context
        self.admins_id = self.context.get_config().get("admins_id", [])

        # emojicdn 以「表情字符 + style 参数」取图；jsdelivr 那类仓库按码点命名，
        # 用字符拼 URL 会 404，缺字形的表情就只能画成方框。
        self.emoji_cdn = "https://emojicdn.elk.sh"
        self.emoji_style = "FACEBOOK"

        self.max_duration = self.rules.source_max_minute * 60
        self.max_size = self.rules.source_max_size * 1024 * 1024
        self.result_ttl = 900

        tz = context.get_config().get("timezone")
        self.timezone = (
            zoneinfo.ZoneInfo(tz) if tz else zoneinfo.ZoneInfo("Asia/Shanghai")
        )

        self.data_dir = Path(get_astrbot_plugin_data_path()) / self._plugin_name
        self.plugin_dir = Path(get_astrbot_plugin_path()) / self._plugin_name
        self.temp_dir = Path(get_astrbot_temp_path())
        self.cookie_dir = self.data_dir / "cookies"
        self.cookie_dir.mkdir(parents=True, exist_ok=True)
        self.default_template_file = self.plugin_dir / "default_template.json"
        self.sample_file = self.plugin_dir / "tests" / "parsers" / "cases.toml"
        self.resource_dir = self.plugin_dir / "resources"
        self.logo_dir = self.resource_dir / "logos"
        self.video_button_path = self.resource_dir / "media_button.png"
        self.font_path = self.resource_dir / "HYSongYunLangHeiW-1.ttf"

        need_save = search_added
        if not self.parsers_template:
            self.parsers_template[:] = self.load_parser_template(
                self.default_template_file
            )
            need_save = True
        elif dropped := drop_retired_platform_limits(self.parsers_template):
            logger.info(
                f"[parser] 已取消独立字数上限，改跟随全局: {', '.join(dropped)}"
            )
            need_save = True
        if need_save:
            self.save_config()

        self.parser = ParserConfig(self.parsers_template)

    @staticmethod
    def load_parser_template(file: Path) -> list[dict[str, Any]]:
        try:
            with file.open(encoding="utf-8-sig") as f:
                template = json.loads(f.read())
                logger.info(f"template loaded: {file}")
                return template
        except Exception as e:
            logger.error(f"template loaded failed: {e}")
            return []

    def add_blacklist(self, umo: str):
        if umo not in self.rules.blacklist:
            self.rules.blacklist.append(umo)
            self.save_config()

    def remove_blacklist(self, umo: str):
        if umo in self.rules.blacklist:
            self.rules.blacklist.remove(umo)
            self.save_config()
