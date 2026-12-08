# 解析器开发指南

本文面向为 `astrbot_plugin_parser` 新增或维护平台解析器的开发者。准备 Python 3.12 或更高版本的 AstrBot 开发环境，将插件放在 `data/plugins/astrbot_plugin_parser`，并在同一环境安装插件依赖和测试依赖。以下命令从 AstrBot 根目录运行。 [插件依赖](requirements.txt)

```bash
python -m pip install -r data/plugins/astrbot_plugin_parser/requirements.txt pytest pytest-asyncio
```

## 插件文件结构

```text
astrbot_plugin_parser/
├── main.py                         # 插件生命周期、消息命令和事件入口
├── core/
│   ├── config.py                   # 配置模型和平台配置容器
│   ├── service.py                  # 解析器注册、路由、登录和媒体加载
│   ├── web_controller.py           # WebUI API 和解析任务
│   ├── sender.py                   # 将解析结果转换为聊天消息
│   ├── renderer.py                 # 预览卡片渲染
│   ├── models/                     # 共享的数据模型
│   │   ├── __init__.py             # 导出公共模型
│   │   ├── content.py              # 内容组件和媒体来源
│   │   ├── result.py               # 解析结果、平台、作者和发送分组
│   │   └── search.py               # 可选平台搜索结果
│   ├── parsers/
│   │   ├── __init__.py             # 导入并导出所有平台解析器
│   │   ├── base.py                 # BaseParser、链接匹配和公共解析能力
│   │   ├── <platform>.py           # 逻辑较少的平台解析器
│   │   ├── bilibili/               # 多模块平台解析器示例
│   │   └── zhihu/                  # 多模块平台解析器示例
│   ├── downloaders/                # HTTP、yt-dlp、MeTube 等下载实现
│   └── utils/                      # Cookie、重定向、限流等共用工具
├── views/parser/                   # WebUI 页面、样式和 JavaScript
├── resources/                      # 字体、图片和平台图标
├── tests/
│   ├── conftest.py                 # 插件级测试 fixtures
│   └── parsers/
│       ├── conftest.py             # 解析器测试 fixtures
│       ├── cases.toml              # 解析器样本输入
│       └── test_<platform>.py      # 平台回归测试
├── _conf_schema.json               # AstrBot 配置项定义
├── default_template.json           # 首次初始化使用的平台配置
├── metadata.yaml                   # 插件元数据和入口声明
├── requirements.txt                # 插件额外依赖
├── README.md                       # 面向使用者的说明
├── DEVELOPMENT.md                  # 本开发指南
└── CHANGELOG.md                    # 插件变更记录
```

新增平台时，解析实现从 `core/parsers/` 开始。导入新解析器后，`ParserService` 会发现其 `BaseParser` 子类，并按配置实例化已启用的平台。平台的配置定义分别位于 `_conf_schema.json` 和 `default_template.json`，配置读取类型位于 `core/config.py`。解析结果与消息发送格式优先复用 `core/models/` 中的模型，媒体下载优先复用 `core/downloaders/`。

如果新增或修改 WebUI 能力，入口分别在 `core/web_controller.py`、`views/parser/` 和 `main.py`。回归测试放在 `tests/parsers/`，链接输入样本统一维护在 `tests/parsers/cases.toml`。

## 可选搜索能力

搜索由各平台解析器选择性实现。`BaseParser.search()` 默认表示不支持搜索，覆盖该方法的平台会自动出现在 `ParserService.searchable_platforms()` 中。搜索结果使用 `SearchResult`，至少提供平台名、条目 ID、标题和可由该平台现有规则解析的 URL；作者、时长、播放量、封面和副标题按平台数据填写。搜索结果选中后，命令和 WebUI 都通过 URL 进入现有解析流程。 [搜索基类](core/parsers/base.py) · [搜索结果模型](core/models/search.py) · [搜索服务](core/service.py)

在解析器中实现 `async def search(self, keyword, *, page=1, count=10)`，将平台响应转换为 `list[SearchResult]`。页码从 1 开始，`count` 表示最多返回数量。若需要展示封面，可覆盖 `search_thumbnail(result)` 并返回由解析器下载器构造的 `ImageContent`，使封面请求沿用平台请求头并按需下载。当前 B 站和抖音是搜索实现示例，平台接口细节分别位于 [B 站搜索](core/parsers/bilibili/api.py) 和 [抖音搜索](core/parsers/douyin/search.py)。

搜索无需新增平台级全局开关。仅启用并实现搜索接口的平台会被列出；平台专属的 Cookie 或结果数量设置按需放入对应解析器配置。新增搜索逻辑时，在 `tests/parsers/` 添加离线响应归一化、解析器委托和失败响应用例，并更新 README 与变更日志。

## 新增平台

### 1. 实现解析器

在 `core/parsers/` 新建模块并继承 `BaseParser`。声明 `platform`，再用 `@handle(keyword, pattern)` 注册链接类型。构造函数接收 `config`，并按需初始化平台客户端或下载器。

逻辑较少的平台可以使用单个 `.py` 文件。请求、响应模型和内容处理较复杂时，可以建立同名包，并以 `__init__.py` 作为解析器入口。

参考实现：

- 单文件解析器：[基类](core/parsers/base.py) · [NGA](core/parsers/nga.py)
- 多模块解析器：[知乎](core/parsers/zhihu/__init__.py) · [B 站](core/parsers/bilibili/__init__.py) · [抖音](core/parsers/douyin/__init__.py)

### 2. 注册解析器

在 `core/parsers/__init__.py` 导入新类并加入 `__all__`。导入模块时，`BaseParser` 会收集解析器子类及其处理方法。运行时，`ParserService.initialize()` 只实例化配置中已启用的平台。

参考 [解析器入口](core/parsers/__init__.py)、[基类](core/parsers/base.py) 和 [服务](core/service.py)。

### 3. 声明平台配置

在 `_conf_schema.json` 的 `parsers_template.templates` 中添加平台配置，并在 `ParserConfig` 声明同名的 `ParserItem` 属性。模板键、`__template_key` 和 `Platform.name` 必须一致。解析器通过 `self.cfg.parser.<平台名>` 读取配置。

模板通常包含 `enable` 和 `use_proxy`。需要手动登录态时，再添加 `cookies`。新增配置字段时，同时更新 `ParserItem` 和对应的 schema 模板。

参考 [配置声明](core/config.py) 和 [配置 Schema](_conf_schema.json)。

### 4. 加入默认配置

若新平台应出现在首次安装的解析器列表中，在 `default_template.json` 添加对应条目。该文件只在现有配置中的解析器列表为空时加载。已有配置可在 AstrBot 插件设置的「解析器」列表中手动添加平台，启用后重新加载插件。 [初始配置](default_template.json)

### 5. 添加测试并更新说明

在 `tests/parsers/test_<平台名>.py` 添加离线用例。面向用户发布新平台支持时，更新 README 的适配矩阵和 `CHANGELOG.md`。如平台同时支持搜索，也应更新搜索能力说明和对应测试。

参考 [测试目录](tests/parsers)、[适配矩阵](README.md) 和 [更新日志](CHANGELOG.md)。

## 解析入口与示例

`keyword` 是输入中必须出现的文字，随后才会用正则搜索。较长的关键字优先，具体路径或子域名适合用来区分不同内容。服务按关键字查找解析器，同一关键字应由一个处理器持有。裸 ID 等确实没有关键字的输入可使用空字符串，并通过正则限制匹配边界。短链可调用 `await self.parse_with_redirect(url, headers=self.headers)`，落地链接也需要被同一个解析器的规则覆盖。只需要取得跳转地址时，调用 `resolve_redirect(self.session, url, retries=2)`。默认读取第一跳，传入 `follow_redirects=True` 可取得最终地址。 [基类](core/parsers/base.py) · [跳转工具](core/utils/redirect.py) · [服务路由](core/service.py)

下面以虚构站点 `media.example` 为例，演示 `core/parsers/sample.py` 的写法。响应模型显式声明必需字段和可选字段。大型平台可把这类模型放在自己的 `models.py`。示例的配置键为 `sample`，可参照 NGA 模板填写。 [现有配置模板](_conf_schema.json)

```python
from re import Match
from typing import ClassVar

import msgspec
from aiohttp import ClientError

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import ParseResult, Platform, VideoContent
from .base import BaseParser, handle


class VideoData(msgspec.Struct):
    title: str
    video_url: str
    duration: float = 0.0
    cover_url: str | None = None


class SampleParser(BaseParser):
    """Parse videos shared from Sample."""

    platform: ClassVar[Platform] = Platform(name="sample", display_name="Sample")

    def __init__(self, config: PluginConfig) -> None:
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "media.example/video/",
        r"https?://media\.example/video/(?P<video_id>[A-Za-z0-9_-]+)",
    )
    async def _parse_video(self, searched: Match[str]) -> ParseResult:
        """Fetch video metadata and build a media result.

        Args:
            searched: Matched video URL containing the video ID.

        Returns:
            The source URL, title, and video content.

        Raises:
            ParseException: The video metadata or media URL is unavailable.
        """
        video_id = searched["video_id"]
        page_url = f"https://media.example/video/{video_id}"
        api_url = f"https://media.example/api/videos/{video_id}"

        try:
            async with self.session.get(api_url, headers=self.headers) as response:
                response.raise_for_status()
                data = msgspec.json.decode(await response.read(), type=VideoData)
        except (ClientError, TimeoutError, msgspec.DecodeError) as exc:
            raise ParseException("无法读取 Sample 视频信息") from exc

        if not data.video_url:
            raise ParseException("Sample 视频地址为空")

        source = self.downloader.download_video(data.video_url)
        cover = (
            self.downloader.download_img(data.cover_url)
            if data.cover_url
            else None
        )
        video = VideoContent(
            source,
            cover=cover,
            duration=data.duration,
        )
        return self.result(url=page_url, title=data.title, contents=[video])
```

## 请求与结果

### 请求与客户端

- 优先复用 `self.session`。它会使用配置中的请求超时和平台代理。 [BaseParser](core/parsers/base.py)

- 需要独立客户端时，通过 `self._resources.push_async_callback(client.close)` 注册关闭回调。服务退出时由 `close_session()` 清理资源。 [自有客户端示例](core/parsers/xiaoheihe/__init__.py)

- 配置了手动 Cookie 的平台可复用 `CookieJar`。只向目标域名传递凭证，日志和测试数据使用占位值。 [CookieJar](core/utils/cookie.py)

- 初始化下载器时传入固定的 `headers` 和 `proxy`。下载器会复制默认请求头，单次调用可传入一整组请求头替换默认值。代理省略或为空时直连。 [HTTP 下载器](core/downloaders/aiohttp.py) · [yt-dlp 下载器](core/downloaders/ytdlp.py)

### 构造解析结果

- 使用 `self.result(...)` 返回 `ParseResult`，平台信息由基类填充。共享模型从 `core.models` 导入，常见预期失败使用 `ParseException`。 [模型入口](core/models/__init__.py) · [异常](core/exception.py)

- 尽量提供来源 URL、标题、作者和适用的时间戳。发布时间使用 Unix 秒，媒体时长使用秒。

- 根据来源内容顺序组装 `Author`、`ImageContent`、`VideoContent` 等组件。视频分集标题、音频曲名和艺人、图片替代文本等已知信息填入对应组件。图文混排使用有序的 `list[Content]`，可同时包含 `TextContent` 和媒体组件。 [内容组件](core/models/content.py)
- 图片、视频和图文尺寸使用 `dimensions=(width, height)`，单位为像素。宽高都有效时提供尺寸，否则使用 `None`。缺失的标题、正文和简介使用空字符串，缺失的封面使用 `None`。
- 解析阶段返回标题、正文和媒体描述，文件获取由后续媒体加载触发。自定义下载可用 `self.cfg.max_size`（字节）和 `self.cfg.max_duration`（秒）限制资源，临时文件写入 `self.cfg.temp_dir`。

### 媒体来源与下载

- 已有文件使用 `MediaSource.from_path(path)`。自定义下载或转码可用 `MediaSource(download_media)` 包装异步函数。已知媒体直链时可使用 `MediaSource.from_url(media_url, load)`。 [媒体来源](core/models/content.py)

- `MediaSource.url` 记录已知直链，未知时为空字符串。作品页地址填入 `ParseResult.url`。只读的 `MediaSource.path` 不会触发下载，`await content.get_path()` 可取得本地文件。批量加载通过 `content.origin` 标识共享来源。

- 图片、音频、视频和普通文件的下载方法均返回按需加载的 `MediaSource`。普通直链使用 `AiohttpDownloader`。需要提取网页媒体信息、下载 HLS 或用 yt-dlp 转封装时，使用 `YtDlpDownloader`。 [HTTP 下载器](core/downloaders/aiohttp.py) · [yt-dlp 下载器](core/downloaders/ytdlp.py)

- 媒体直链需要浏览器指纹时，可使用 `CurlCffiDownloader`，并通过 `impersonate` 选择浏览器，默认值为 `"chrome"`。通过 MeTube 服务下载时，使用 `MetubeDownloader` 提交任务并取回文件。独立下载器都要注册 `close` 回调。 [curl_cffi 下载器](core/downloaders/curl_cffi.py) · [MeTube 下载器](core/downloaders/metube.py)

- 媒体组件的 `size` 记录解析阶段已知的文件大小，未知时为 `0`。下载完成后，可从 `MediaUpdate.size_bytes` 读取本地文件的实际大小。 [内容模型](core/models/content.py) · [加载结果](core/models/result.py)

- WebUI、命令层和卡片渲染共用 `ParserService.load_media(result)`。该接口控制并发、校验成品文件大小，并产出携带媒体来源、本地路径和文件大小或异常的 `MediaUpdate`。可用 `sources` 只加载选中的附件。提前结束消费时用 `contextlib.aclosing()` 关闭生成器并释放下载任务。 [媒体加载接口](core/service.py)

### 内容顺序与发送

- 常规结果只填 `contents`。需要指定内容次序时，提供有序的 `send_groups`，发送器会按顺序合并内容。 [知乎内容顺序示例](core/parsers/zhihu/__init__.py)

- 发送组可通过 `render_card` 和 `forward` 显式覆盖信息卡渲染和合并转发。字段为 `None` 时使用发送配置中的信息卡开关和 aiocqhttp 合并转发阈值。会话开关、命令文案、渲染和实际发送由调用层处理。 [发送实现](core/sender.py)

## 可选登录

需要交互登录时，在解析器初始化时将 `self.login_flow` 绑定到登录对象的异步生成器方法。生成器产出 `LoginEvent`，二维码就绪时使用 `LoginStatus.QR_READY` 并附上 PNG 字节，随后报告扫码和终态。登录实现负责保存凭证，并在生成器提前关闭时清理状态。调用方通过 `ParserService.find_login_platforms(query)` 找到启用的平台，再通过 `ParserService.login(platform.name)` 消费事件。 [B 站登录实现](core/parsers/bilibili/login.py) · [登录服务](core/service.py)

## 测试

在 `tests/parsers` 复用 `make_parser`、`http`、`response` 和 `downloader` fixtures。从 `search_url()` 走到 `parse()`，通过模拟 HTML、JSON 或 SDK 响应断言实际生成的结果。为新增的链接类型、回退路径和预期错误补用例。 [共享 fixtures](tests/parsers/conftest.py) · [知乎回归测试](tests/parsers/test_zhihu.py)

```python
import pytest

from data.plugins.astrbot_plugin_parser.core.parsers.sample import SampleParser


@pytest.mark.asyncio
async def test_sample_video(make_parser, http, response, downloader):
    parser = make_parser(SampleParser)
    page_url = "https://media.example/video/123"
    video_url = "https://cdn.example/video.mp4"
    http.get.side_effect = [
        response({"title": "Sample video", "video_url": video_url, "duration": 12})
    ]

    result = await parser.parse(*parser.search_url(f"Watch: {page_url}"))

    assert result.url == page_url
    assert result.title == "Sample video"
    (video,) = result.video_contents
    assert video.duration == 12
    downloader.download_video.assert_called_once_with(video_url)
```

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/parsers/test_sample.py
python -m pytest -q data/plugins/astrbot_plugin_parser/tests
```

解析样本统一维护在 `tests/parsers/cases.toml`，使用 `[平台.场景]` 命名。`url` 填用户会提交的原始输入，可以是链接、分享文案或作品号，`desc` 用一句话说明测试目的。新增记录会自动纳入离线匹配测试，设置 `reject = true` 可验证指定平台会拒绝该输入。B 站分集用例可用 `expected_part` 指定应选中的分集。换链时保留 `desc` 描述的场景特征。 [链接样本](tests/parsers/cases.toml) · [离线匹配测试](tests/parsers/test_cases.py)

可公开访问的链接可加 `live = true`，让同一条记录参与在线冒烟。指定 `media = "video"` 等媒体类型可验证解析结果包含对应内容。默认测试使用离线样本和模拟响应。在线冒烟需要可访问上游平台的网络，可按平台或场景筛选。 [在线冒烟测试](tests/parsers/test_live.py)

WebUI 输入框右侧的测试链接下拉菜单从 `cases.toml` 读取当前平台的正例，直接显示每条样本的 `desc`。给边界用例设置 `webui = false` 可将其从菜单隐藏，仍可运行自动测试。选中样本后，会用这个平台的当前配置在线解析。 [链接样本](tests/parsers/cases.toml)

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/parsers/test_live.py --live-parser -k bilibili
python -m pytest -q "data/plugins/astrbot_plugin_parser/tests/parsers/test_live.py::test_live_parser[bilibili.shared_part]" --live-parser
```
