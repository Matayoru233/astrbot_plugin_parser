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
│   │   ├── content.py              # 解析内容组件
│   │   ├── login.py                # 平台登录状态、事件和凭据
│   │   ├── media.py                # 媒体来源和加载结果
│   │   ├── result.py               # 解析结果、平台、作者和发送分组
│   │   └── search.py               # 可选平台搜索结果
│   ├── login/
│   │   ├── base.py                 # HTTP 扫码登录基类和协议类型
│   │   └── qr.py                   # 通用二维码轮询和事件转换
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
│   ├── parsers/                     # 平台回归测试、共享 fixtures 和 cases.toml
│   ├── downloaders/                 # 媒体下载和清理
│   ├── renderer/                    # 预览卡片和搜索结果图片
│   ├── utils/                       # 共享工具
│   ├── smoke/                       # 手动启用的在线冒烟测试
│   ├── test_main_*.py               # main.py 的消息与命令入口
│   └── test_<module>.py             # core 顶层模块，例如 test_web_controller.py
├── _conf_schema.json               # AstrBot 配置项定义
├── default_template.json           # 首次初始化的平台配置和启用名单
├── metadata.yaml                   # 插件元数据和入口声明
├── requirements.txt                # 插件额外依赖
├── README.md                       # 面向使用者的说明
├── DEVELOPMENT.md                  # 本开发指南
└── CHANGELOG.md                    # 插件变更记录
```

新增平台时，解析实现从 `core/parsers/` 开始。导入新解析器后，`ParserService` 会发现其 `BaseParser` 子类，并按配置实例化已启用的平台。平台的配置定义分别位于 `_conf_schema.json` 和 `default_template.json`，配置读取类型位于 `core/config.py`。解析结果与消息发送格式优先复用 `core/models/` 中的模型，媒体下载优先复用 `core/downloaders/`。

如果新增或修改 WebUI 能力，入口分别在 `core/web_controller.py`、`views/parser/` 和 `main.py`。WebUI 接口回归测试放在 `tests/test_web_controller.py`，平台解析回归测试放在 `tests/parsers/`，链接输入样本统一维护在 `tests/parsers/cases.toml`。

## 可选搜索能力

搜索由各平台解析器选择性实现。`BaseParser.search()` 默认表示不支持搜索，覆盖该方法的平台会自动出现在 `ParserService.searchable_platforms()` 中。搜索结果使用 `SearchResult`，至少提供平台名、条目 ID、标题和可由该平台现有规则解析的 URL；作者、时长、播放量、封面和副标题按平台数据填写。搜索结果选中后，命令和 WebUI 都通过 URL 进入现有解析流程。 [搜索基类](core/parsers/base.py) · [搜索结果模型](core/models/search.py) · [搜索服务](core/service.py)

在解析器中实现 `async def search(self, keyword, *, page=1, count=10)`，将平台响应转换为 `list[SearchResult]`。页码从 1 开始，`count` 表示最多返回数量。若需要展示封面，可覆盖 `search_thumbnail(result)` 并返回由解析器下载器构造的 `ImageContent`，使封面请求沿用平台请求头并按需下载。当前 B 站和抖音是搜索实现示例，平台接口细节分别位于 [B 站搜索](core/parsers/bilibili/api.py) 和 [抖音搜索](core/parsers/douyin/search.py)。

搜索无需新增平台级全局开关。仅启用并实现搜索接口的平台会被列出；平台专属的 Cookie 或结果数量设置按需放入对应解析器配置。新增搜索逻辑时，在 `tests/parsers/` 添加离线响应归一化、解析器委托和失败响应用例，并更新 README 与变更日志。

## 实况照片

解析器可用 `live_photo()` 配对短片和静态预览并构造 `LivePhotoContent`。需要合并时，可将原始短片和可选配乐交给 `combine_live_photos()`，再把返回值放入 `SendGroup.combined_video`。在解析结果和发送组中保留同一批实况照片对象，聊天和 WebUI 就能在合成失败或超限时回退到分段。以视频编码的动图使用 `VideoContent(animated=True)`，发送失败时可回退到封面。 [实况照片工具](core/utils/live_photo.py) · [发送组模型](core/models/result.py)

## 新增平台

### 1. 实现解析器

在 `core/parsers/` 新建模块并继承 `BaseParser`。声明 `platform`，再用 `@handle(keyword, pattern)` 注册链接类型。构造函数接收 `config`，并按需初始化平台客户端或下载器。

单文件平台可直接使用 `core/parsers/<平台>.py`。平台需要多个模块时，将它们放进 `core/parsers/<平台>/`。解析器实现在 `parser.py`，登录逻辑在 `login.py`，`__init__.py` 只负责导出解析器和公开类型。

参考实现：

- 单文件解析器：[基类](core/parsers/base.py) · [NGA](core/parsers/nga.py)
- 多模块解析器：[知乎](core/parsers/zhihu/parser.py) · [B 站](core/parsers/bilibili/parser.py) · [抖音](core/parsers/douyin/parser.py)

### 2. 注册解析器

在 `core/parsers/__init__.py` 导入新类并加入 `__all__`。导入模块时，`BaseParser` 会收集解析器子类及其处理方法。运行时，`ParserService.initialize()` 只实例化配置中已启用的平台。

参考 [解析器入口](core/parsers/__init__.py)、[基类](core/parsers/base.py) 和 [服务](core/service.py)。

### 3. 声明平台配置

在 `_conf_schema.json` 的 `parsers_template.templates` 中添加平台配置，并在 `ParserConfig` 声明同名的 `ParserItem` 属性。模板键、`__template_key` 和 `Platform.name` 必须一致。解析器通过 `self.cfg.parser.<平台名>` 读取配置。

模板通常包含 `enable` 和 `use_proxy`。需要手动登录态时，再添加 `cookies`。新增配置字段时，同时更新 `ParserItem` 和对应的 schema 模板。

参考 [配置声明](core/config.py) 和 [配置 Schema](_conf_schema.json)。

### 4. 加入初始配置

解析器列表为空时，插件用 `default_template.json` 初始化平台配置。已有配置可在 AstrBot 插件设置的「解析器」列表中手动添加或启用平台，保存后重新加载插件。该文件由标准 JSON 解析器读取，维护说明写在本节。 [初始配置](default_template.json)

- 每个条目都显式填写布尔值 `enable`。新增平台一律填 `"enable": false`，用户可按需启用。
- 默认启用名单限于国内普通用户日常分享链接的主流平台。当前名单为 B 站、抖音、快手、小红书、微博、知乎和微信公众号。
- 主要面向特定圈子或专业用途的平台，以及常用链接依赖代理、额外登录态或独立服务的平台，默认填 `"enable": false`。
- 调整启用名单时，在 PR 中说明平台的日常使用场景，以及新用户能否用公开链接直接解析，再同步更新 README 的配置说明。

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

        source = self.downloader.download(data.video_url, default_suffix=".mp4")
        cover = (
            self.downloader.download(data.cover_url, default_suffix=".jpg")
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

- 需要独立客户端时，通过 `self._resources.push_async_callback(client.close)` 注册关闭回调。服务退出时由 `close_session()` 清理资源。 [自有客户端示例](core/parsers/xiaoheihe/parser.py)

- 配置了手动 Cookie 的平台可复用 `CookieJar`。平台负责选择需要认证的请求和处理平台特有的跨域规则。 [CookieJar 接口](#cookiejar-接口)

- 初始化下载器时传入固定的 `headers` 和 `proxy`。下载器会复制默认请求头，单次调用可传入一整组请求头替换默认值。代理省略或为空时直连。 [HTTP 下载器](core/downloaders/aiohttp.py) · [yt-dlp 下载器](core/downloaders/ytdlp.py)

### CookieJar 接口

`CookieJar(config, parser_cfg, domain)` 从平台配置读取 Cookie 请求头或 Netscape 文件内容。手填请求头里的 Cookie 作用于 `domain` 及其子域，路径为 `/`，仅用于 HTTPS。Netscape 记录按各自的域名、路径、HTTPS 标记和过期时间匹配。

| 接口 | 用法 |
| --- | --- |
| `get_cookie_header_for_url(url)` | 按实际请求 URL 生成 Cookie 请求头的值。没有匹配项时返回空字符串。 |
| `get_cookie_header(path="/", secure=True, domain=None)` | 已知请求路径、HTTPS 和主机名时使用。省略主机名时使用默认域名。结果按 Cookie 路径长度降序排列并保留同名项。 |
| `get(path="/", secure=True, domain=None)` | 以字典返回匹配项。存在同名 Cookie 时，优先保留路径最长的项。 |
| `cookie_file` | 按需生成或复用 Netscape 文件，可传给 yt-dlp 的 `cookiefile` 或 gallery-dl 的 `--cookies`。配置为空或没有未过期的 Cookie 时返回 `None`。 |
| `update_from_response(set_cookie_headers)` | 把可信平台响应的多个 `Set-Cookie` 值合并到当前内存。缺少 `Domain` 时使用默认域名及其子域，缺少 `Path` 时使用 `/`。修改平台配置会重置这些记录。 |
| `cookies` | 查看当前 Cookie 记录。列表及其中的 `Cookie` 对象按只读使用。可用 `Cookie.is_expired()` 检查过期时间，或用 `Cookie.match(domain, path, secure)` 检查请求匹配情况。 |
| `cookies_str` | 获取所有域名和路径下未过期的 Cookie 文本。构造 HTTP 请求时使用按 URL 匹配的接口。 |

在解析器方法里，发送请求前按目标地址取 Cookie。日志和测试只使用占位值。

```python
jar = CookieJar(self.cfg, self.mycfg, domain="media.example")
url = "https://media.example/watch/123"
headers = self.headers.copy()
if cookie := jar.get_cookie_header_for_url(url):
    headers["Cookie"] = cookie
async with self.session.get(url, headers=headers) as response:
    return await response.text()
```

### 构造解析结果

- 使用 `self.result(...)` 返回 `ParseResult`，平台信息由基类填充。共享模型从 `core.models` 导入，常见预期失败使用 `ParseException`。 [模型入口](core/models/__init__.py) · [异常](core/exception.py)

- 尽量提供来源 URL、标题、作者和适用的时间戳。发布时间使用 Unix 秒，媒体时长使用秒。

- 根据来源内容顺序组装 `Author`、`ImageContent`、`VideoContent` 等组件。视频分集标题、音频曲名和艺人、图片替代文本等已知信息填入对应组件。图文混排使用有序的 `list[Content]`，可同时包含 `TextContent` 和媒体组件。 [内容组件](core/models/content.py)
- 图片、视频和图文尺寸使用 `dimensions=(width, height)`，单位为像素。宽高都有效时提供尺寸，否则使用 `None`。缺失的标题、正文和简介使用空字符串，缺失的封面使用 `None`。
- 解析阶段返回标题、正文和媒体描述，文件获取由后续媒体加载触发。自定义下载可用 `self.cfg.max_size`（字节）和 `self.cfg.max_duration`（秒）限制资源，临时文件写入 `self.cfg.temp_dir`。

### 媒体来源与下载

- 已有文件使用 `MediaSource.from_path(path)`。自定义下载或转码可用 `MediaSource(download_media)` 包装异步函数。已知媒体直链时可使用 `MediaSource.from_url(media_url, load)`。 [媒体来源](core/models/media.py)

- `MediaSource.url` 记录已知直链，未知时为空字符串。作品页地址填入 `ParseResult.url`。只读的 `MediaSource.path` 不会触发下载，`await content.get_path()` 可取得本地文件。批量加载通过 `content.origin` 标识共享来源。

- 图片、音频、视频和普通文件的下载方法均返回按需加载的 `MediaSource`。普通直链使用 `AiohttpDownloader`。需要提取网页媒体信息、下载 HLS 或用 yt-dlp 转封装时，使用 `YtDlpDownloader`。 [HTTP 下载器](core/downloaders/aiohttp.py) · [yt-dlp 下载器](core/downloaders/ytdlp.py)

- 下载器直接继承 `BaseDownloader`，实现 `download()`，并按需实现 `close()`。直链优先使用显式 `file_name`，自动命名时依次采用可识别的 URL 后缀、文件头、响应 `Content-Type` 和 `default_suffix`。直链缓存、重试和备用地址切换由 `download_http()` 统一处理。 [下载器接口](core/downloaders/base.py) · [直链下载](core/downloaders/common.py) · [文件工具](core/utils/media_files.py)

- 媒体直链需要浏览器指纹时，可使用 `CurlCffiDownloader`，并通过 `impersonate` 选择浏览器，默认值为 `"chrome"`。通过 MeTube 服务下载时，使用 `MetubeDownloader` 提交任务并取回文件。独立下载器都要注册 `close` 回调。 [curl_cffi 下载器](core/downloaders/curl_cffi.py) · [MeTube 下载器](core/downloaders/metube.py)

- 媒体组件的 `size` 记录解析阶段已知的文件大小，未知时为 `0`。下载完成后，可从 `MediaUpdate.size_bytes` 读取本地文件的实际大小。 [内容模型](core/models/content.py) · [加载结果](core/models/media.py)

- WebUI、命令层和卡片渲染共用 `ParserService.load_media(result)`。该接口控制并发、校验成品文件大小，并产出携带媒体来源、本地路径和文件大小或异常的 `MediaUpdate`。可用 `sources` 只加载选中的附件。提前结束消费时用 `contextlib.aclosing()` 关闭生成器并释放下载任务。 [媒体加载接口](core/service.py)

### 内容顺序与发送

- 常规结果只填 `contents`。需要指定内容次序时，提供有序的 `send_groups`，发送器会按顺序合并内容。 [知乎内容顺序示例](core/parsers/zhihu/parser.py)

- 文章引用、正文链接和投票分别使用 `QuoteContent`、`LinkContent` 和 `PollContent`。公开服务通过 `ContentItem.text` 返回这些内容的文本表示。评论的 `body` 可按顺序混排 `TextContent` 和 `StickerContent`，贴图加载失败时显示原占位文本。 [内容模型](core/models/content.py) · [公开服务适配](core/public_api.py)

- 发送组可通过 `render_card` 和 `forward` 显式覆盖信息卡渲染和合并转发。字段为 `None` 时使用发送配置中的信息卡开关和 aiocqhttp 合并转发阈值。会话开关、命令文案、渲染和实际发送由调用层处理。 [发送实现](core/sender.py)

## 可选登录

平台的登录实现放在 `core/parsers/<平台>/login.py`。接入 HTTP 扫码登录时，继承 `QRLoginProvider`，实现 `create_qr_challenge()`、`poll_qr_status()` 和 `get_current_user()`。在 `parser.py` 中用平台登录类构造 `QRLogin`，将 `run()` 绑定到 `self.login_flow`，需要查询登录状态时将 `check()` 绑定到 `self.check_login`。 [登录基类](core/login/base.py) · [通用扫码流程](core/login/qr.py) · [抖音登录实现](core/parsers/douyin/login.py)

B 站和小黑盒等使用自定义登录流程的平台可直接绑定回调。登录生成器用 `LoginEvent` 报告二维码和扫码状态，确认登录后产出 `LoginCredential`，由 `ParserService` 写回插件配置。可选的 `self.check_login` 接收当前 Cookie，返回 `True` 表示验证成功，`False` 表示凭据无效，`None` 表示暂时无法确认。 [B 站登录实现](core/parsers/bilibili/login.py) · [登录服务](core/service.py)

「平台管理」通过 `GET /platforms?include_disabled=1` 获取平台状态，通过 `POST /platforms/config` 保存 `platform` 和 `enabled` 或 `cookies`。切换启用状态时，服务即时更新解析、搜索和扫码入口。接口只返回平台能力和凭据状态。 [Web 控制器](core/web_controller.py)

视图文案统一维护在 `.astrbot-plugin/i18n` 的 `views.parser` 下。修改文案后重载插件，WebUI 即可读取新的翻译。

解析时用 `PluginConfig.get_cookies(platform)` 读取配置。平台刷新凭据时，通过 `PluginConfig.set_cookies(platform, cookies, expected=previous)` 保存，确保刷新期间扫码换号后仍使用新账号。下载器所需的 Netscape 文件可由 `CookieJar.cookie_file` 从当前配置生成。 [配置接口](core/config.py) · [CookieJar](core/utils/cookie.py)

## 插件 API

在 AstrBot 4.30.4 或更新版本中启用「万能解析」后，插件会自动注册 `media-parser` 服务。

以下示例在调用插件的异步方法内执行。

```python
from astrbot.api.star import ServiceUnavailableError

try:
    parser = await self.context.service.require(
        plugin_id="饰乐/astrbot_plugin_parser",
        service_id="media-parser",
        timeout=0,
    )
    batch = await parser.search("AstrBot", limit=3)
    if batch["results"]:
        post = await parser.parse(batch["results"][0]["url"], download_media=True)
        yield event.plain_result(post["title"] or post["text"])
except ServiceUnavailableError:
    yield event.plain_result("万能解析服务当前不可用")
```

| 方法 | 用途 |
| --- | --- |
| `list_platforms()` | 列出已启用的平台及 `supports_search`。 |
| `search(query, *, platform=None, page=1, limit=10)` | 指定平台搜索，或按配置顺序返回第一批有结果的候选。结果附带命中的平台和尝试顺序。 |
| `parse(url, *, platform=None, download_media=False)` | 返回帖子元数据、有序正文和媒体、转发内容。传入 `download_media=True` 可同时加载媒体、封面和头像。 |

媒体条目的 `media` 和可选的 `cover` 都含 `url`、`path`、`size_bytes` 和 `error`。下载成功时返回本机临时路径，调用方应及时使用。下载失败的条目标记为 `limit` 或 `unavailable`，其余条目仍可使用。调用方可用自己的消息事件发送结果。

插件重载后请重新获取服务句柄。参数无效、平台不可用或链接不受支持时会抛出 `ValueError`，平台报告解析失败时会抛出 `RuntimeError`。接口和返回类型见 [服务契约](contract/media-parser/__init__.pyi)。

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
    downloader.download.assert_called_once_with(video_url, default_suffix=".mp4")
```

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/parsers/test_sample.py
python -m pytest -q data/plugins/astrbot_plugin_parser/tests
```

从 AstrBot 根目录运行以下命令查看插件的语句覆盖率和未覆盖行。覆盖率命令使用 AstrBot 开发依赖中的 `pytest-cov`。

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests --cov=data.plugins.astrbot_plugin_parser --cov-report=term-missing
```

解析样本统一维护在 `tests/parsers/cases.toml`，使用 `[平台.场景]` 命名。`url` 填平台支持的原始输入，可以是链接、分享文案或作品号，`desc` 用一句话说明测试目的。新增记录会自动纳入离线匹配测试。B 站分集用例可用 `expected_part` 指定应选中的分集。换链时保留 `desc` 描述的场景特征。 [链接样本](tests/parsers/cases.toml) · [离线匹配测试](tests/parsers/test_cases.py)

可公开访问的链接可加 `live = true`，让同一条记录参与在线冒烟。指定 `media = "video"` 等媒体类型可验证解析结果包含对应内容。默认测试使用离线样本、模拟响应和本地 HTTP 服务。在线冒烟需要可访问上游平台的网络，可按平台或场景筛选。 [在线冒烟测试](tests/smoke/test_live.py)

WebUI 输入框旁的「测试链接」菜单列出 `cases.toml` 中当前平台的样例。点击样例会用当前平台的配置在线解析。 [链接样本](tests/parsers/cases.toml)

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/smoke/test_live.py --live-parser -k bilibili
python -m pytest -q "data/plugins/astrbot_plugin_parser/tests/smoke/test_live.py::test_live_parser[bilibili.shared_part]" --live-parser
```
