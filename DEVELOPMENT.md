# 解析器开发指南

本文面向为 `astrbot_plugin_parser` 新增或维护平台解析器的开发者。准备 Python 3.12 或更高版本的 AstrBot 开发环境，将插件放在 `data/plugins/astrbot_plugin_parser`，并在同一环境安装插件依赖和测试依赖。以下命令从 AstrBot 根目录运行。各平台实现入口和特殊行为见 [解析器索引](PARSERS.md)。 [插件依赖](requirements.txt)

```bash
python -m pip install -r data/plugins/astrbot_plugin_parser/requirements.txt pytest pytest-asyncio
```

## 开发约束

代理工作规则见 [AGENTS.md](AGENTS.md)。

## 插件架构

```mermaid
flowchart TB
    subgraph Entry["请求入口"]
        Command["命令层<br/>聊天命令与消息监听"]
        LLM["LLM 工具层<br/>search_media · parse_media_url"]
        Frontend["前端<br/>views/parser/api.js"]
        Web["WebController<br/>插件 Web API"]
        OtherPlugin["其他 AstrBot 插件"]
        Public["公共 API<br/>MediaParserImpl"]
        Frontend -->|Bridge| Web
        OtherPlugin -->|media-parser| Public
    end

    Service["服务层<br/>ParserService"]
    Parser["解析层<br/>BaseParser 与各平台实现"]
    Sender["发送器<br/>MessageSender"]
    Renderer["渲染器<br/>帖子信息卡与搜索候选图"]
    Downloader["下载器<br/>HTTP、yt-dlp、MeTube"]
    Files["AstrBot 文件服务<br/>预览令牌"]

    subgraph Shared["共享层"]
        Models["模型层<br/>Post、Content、MediaSource"]
        Config["配置层<br/>PluginConfig 与配置 Schema"]
        Utils["工具层<br/>链接、正文与媒体处理"]
        QR["扫码登录工具<br/>core/login/"]
    end

    Command -->|解析、搜索、登录| Service
    LLM -->|解析、搜索| Service
    Web --> Service
    Public -->|列出平台、搜索、解析| Service
    Web -->|发布预览| Files
    Service -->|按平台委托| Parser
    Parser -->|准备媒体来源| Downloader
    Command --> Sender
    LLM --> Sender
    Command -->|生成搜索候选图| Renderer
    Sender -->|渲染信息卡| Renderer
    Sender -->|加载媒体| Service
    Renderer -->|加载卡片素材| Service
    Service -.->|读取配置| Config
    Parser -.->|构造 Post| Models
    Service -.->|访问 MediaSource| Models
    Models -->|执行媒体加载回调| Downloader
    Parser -.-> Utils
    Parser -.->|复用扫码流程| QR
```

实线表示调用，虚线标出共享依赖。命令和 LLM 工具在 `main.py` 注册。聊天入口和 `parse_media_url` 解析后调用发送器，由发送器交给聊天适配器。`search_media` 向 LLM 返回候选链接。前端通过 Bridge 发起解析、搜索和登录，通过 AstrBot 文件令牌读取 Web API 发布的媒体预览。 [插件入口](main.py) · [Web API](core/web_controller.py) · [前端请求](views/parser/api.js)

其他插件通过 AstrBot 服务注册表获取 `media-parser`。运行时契约是 `service_protocol.py` 中的 `MediaParser`，实现 `MediaParserImpl` 委托 `ParserService`，返回序列化的帖子并按调用选项加载媒体。WebUI 搜索也复用公开 API 模块的 `serialize_post()`，再附加自己的候选编号。 [插件 API](#插件-api) · [服务协议](service_protocol.py) · [公开服务实现](core/public_api.py)

聊天入口提取 QQ 分享卡字段，并将卡片解析或标题搜索交给服务层调度。服务层统一协调消息匹配和去重，并根据发送结果记录去重状态。平台解析器负责请求和转换平台数据。插件入口装配帖子信息卡渲染器并传给发送器。 [消息入口](main.py) · [服务层](core/service.py)

解析器把平台响应转为 `Post`，并在媒体组件中保存 `MediaSource`。服务层负责媒体加载的并发和大小限制，由 `MediaSource` 获取本地文件或执行加载回调。服务层还调度平台的扫码和凭据校验流程，部分平台复用 `core/login/` 的通用扫码能力。配置也供解析器、发送器和渲染器读取。 [服务层](core/service.py) · [媒体来源](core/models/media.py) · [扫码登录](core/login/qr.py)

服务层缓存近期帖子和搜索页。帖子按解析路由、原始输入和评论采集配置区分，保留分集和查询参数造成的差异。搜索页按平台、查询词、页码和请求条数区分，保留平台返回的整批候选。缓存按平台配置的凭据隔离，保存新凭据或切换平台启用状态时清理该平台的条目。旧搜索接口的空列表可能来自上游错误，因此服务层只缓存非空结果。 [缓存](core/cache.py) · [服务层](core/service.py)

WebUI 的解析任务用 `WebItem` 保存有序的展示条目，用 `WebAsset` 保存按 `MediaSource` 共享的文件状态。结果响应按条目顺序生成 `media` 表，正文和封面等位置通过索引引用该表。图集条目通过 `items` 和 `soundtrack` 引用同一张表，`background_start` 表示配乐起点。预览按条目的展示类型发布，下载按索引找到对应资源。 [WebUI 控制器](core/web_controller.py)

## 插件文件结构

```text
astrbot_plugin_parser/
├── main.py                         # 插件生命周期、聊天命令、消息监听和 LLM 工具
├── service_protocol.py             # media-parser 运行时服务协议
├── contract/media-parser/          # 供调用插件引用的接口类型
├── core/
│   ├── config.py                   # 配置模型和平台配置容器
│   ├── cache.py                    # 帖子、搜索页和评论页的内存缓存
│   ├── service.py                  # 解析器注册、路由、登录和媒体加载
│   ├── public_api.py               # 跨插件 API 实现和公开结果序列化
│   ├── web_controller.py           # WebUI API 和解析任务
│   ├── sender.py                   # 将解析结果转换为聊天消息
│   ├── renderer/                   # 帖子信息卡和搜索候选图
│   ├── models/                     # 共享的数据模型
│   │   ├── __init__.py             # 导出公共模型
│   │   ├── content.py              # 解析内容组件
│   │   ├── login.py                # 平台登录状态、事件和凭据
│   │   ├── media.py                # 媒体来源和加载结果
│   │   └── post.py                 # 帖子、搜索候选、平台、作者和评论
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
│   ├── test_live_parser.py          # 手动启用的在线冒烟测试
│   ├── test_main_*.py               # main.py 的消息与命令入口
│   └── test_<module>.py             # core 顶层模块，例如 test_web_controller.py
├── _conf_schema.json               # AstrBot 配置项定义和初始平台条目
├── metadata.yaml                   # 插件元数据和入口声明
├── requirements.txt                # 插件额外依赖
├── README.md                       # 面向使用者的说明
├── DEVELOPMENT.md                  # 本开发指南
├── PARSERS.md                      # 各平台解析器实现与行为索引
└── CHANGELOG.md                    # 插件变更记录
```

新增平台时，解析实现从 `core/parsers/` 开始。导入新解析器后，`ParserService` 会发现其 `BaseParser` 子类，并按配置实例化已启用的平台。平台模板和默认条目位于 `_conf_schema.json`，配置读取类型位于 `core/config.py`。解析结果与消息发送格式优先复用 `core/models/` 中的模型，媒体下载优先复用 `core/downloaders/`。

如果新增或修改 WebUI 能力，入口分别在 `core/web_controller.py`、`views/parser/` 和 `main.py`。WebUI 接口回归测试放在 `tests/test_web_controller.py`，平台解析回归测试放在 `tests/parsers/`，链接输入样本统一维护在 `tests/parsers/cases.toml`。

前端的 Bridge 路由和请求参数集中在 `views/parser/api.js`。页面模块负责轮询、渲染、弹窗和订阅的生命周期。 [WebUI 请求](views/parser/api.js)

## 可选搜索能力

搜索由各平台解析器选择性实现。`BaseParser.search()` 默认表示不支持搜索，覆盖该方法的平台会自动出现在 `ParserService.searchable_platforms()` 中。搜索结果使用 `Post`，填写平台、`source_id`、标题和可由该平台现有规则解析的 URL。作者、时长、观看量、封面和摘要按平台数据填写。聊天和 WebUI 选中候选项后，根据 URL 解析并将详情补充到搜索结果。 [搜索基类](core/parsers/base.py) · [帖子模型](core/models/post.py) · [搜索服务](core/service.py)

在解析器中实现 `async def search(self, keyword, *, page=1, count=10)`，将平台响应转换为 `list[Post]`。页码从 1 开始，`count` 表示请求目标数量。支持页大小的接口将数量约束下推到请求，固定页大小的接口保留整页，游标搜索按实际响应边界分页。解析器和服务层保留所请求批次里的全部有效候选。未加载的正文使用 `contents=None`，时长以秒为单位。封面填入 `Post.cover`，使用解析器下载器构造的 `MediaSource`，沿用平台请求头并按需加载。平台接口示例见 [B 站搜索](core/parsers/bilibili/api.py) 和 [抖音搜索](core/parsers/douyin/search.py)。

聊天命令、分享卡片搜索兜底、LLM 工具和 WebUI 从 `collection.search_count` 读取请求目标。聊天候选卡每页最多展示该数量，回复 `页2` 等可请求同一平台的其他页。WebUI 按来源顺序追加完整原生页，候选封面仍按需加载。跨插件调用由调用方传入 `limit`。

搜索无需新增平台级全局开关。仅启用并实现搜索接口的平台会被列出；平台专属的 Cookie 或结果数量设置按需放入对应解析器配置。新增搜索逻辑时，在 `tests/parsers/` 添加离线响应归一化、解析器委托和失败响应用例，并更新 README 与变更日志。

给平台添加搜索能力时，在 `main.py` 的 `SEARCH_COMMANDS` 字典中以命令名为键、平台标识为值登记聊天命令。插件自动生成全小写别名。

搜索响应沿用 `Post` 字段名，`platform` 和 `author` 与公开解析响应使用同样的对象结构，`cover` 和 `author.avatar` 使用 `MediaAsset`。时长以秒为单位，未知的时长或观看量返回 `null`。WebUI 在候选进入视口后用 `candidate_id` 请求 `/search/thumbnail`，通过共享媒体队列和文件令牌发布封面预览。请求头像时同时传入 `kind=avatar`。

## 图集与实况照片

平台提供独立相册、轮播或附件批次时，用 `GalleryContent` 按来源顺序保存静图、动图、实况照片和视频，可附带共享配乐和以秒为单位的播放起点。图集作为一项存入正文，正文插图继续留在原段落位置。信息卡按原顺序渲染图集条目，公开服务按相同顺序返回原有的扁平媒体列表。 [内容组件](core/models/content.py) · [图集遍历](core/utils/gallery.py)

解析器可用 `live_photo()` 配对原始短片和静态预览，构造 `LivePhotoContent`。发送器为全部由实况照片组成的有声图集调用 `combine_live_photos()`，按图集的配乐起点混音。合成失败或超限时逐项发送原图集。共享配乐保留在解析结果中，聊天只在合成视频时使用它。带配乐的单张静图沿用单图发送策略。WebUI 在浏览器中播放配乐和原媒体，无配乐或配乐无法播放时使用缩略图网格。以视频编码的动图使用 `VideoContent(animated=True)`，发送失败时可回退到封面。 [发送器](core/sender.py) · [实况照片工具](core/utils/live_photo.py)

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

在 `parsers_template.default` 数组中添加初始条目，将 `__template_key` 设为对应平台的模板键。AstrBot 首次创建插件配置或补齐缺失的解析器列表时会填入这组条目。已有列表会保留，包括手动清空的列表。可在 AstrBot 插件设置的「解析器」中添加或启用平台。 [配置 Schema](_conf_schema.json)

- 每个条目都显式填写布尔值 `enable`。新增平台一律填 `"enable": false`，用户可按需启用。
- 默认启用名单限于国内普通用户日常分享链接的主流平台。
- 主要面向特定圈子或专业用途的平台，以及常用链接依赖代理、额外登录态或独立服务的平台，默认填 `"enable": false`。
- 调整启用名单时，在 PR 中说明平台的日常使用场景，以及新用户能否用公开链接直接解析，再同步更新 README 的配置说明。

### 5. 添加测试并更新说明

按 `core/parsers/` 的平台结构在 `tests/parsers/` 添加离线用例。单文件实现对应 `test_<平台名>.py`，包实现对应 `<平台名>/` 测试包，按需使用 `test_parser.py`、`test_search.py`、`test_login.py` 等文件。面向用户发布新平台支持时，更新 README 的适配矩阵和 `CHANGELOG.md`。如平台同时支持搜索，也应更新搜索能力说明和对应测试。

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
from ..models import Post, Platform, VideoContent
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
    async def _parse_video(self, searched: Match[str]) -> Post:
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
        return Post(
            platform=self.platform, url=page_url, title=data.title, contents=[video]
        )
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
| `update_from_response(set_cookie_headers)` | 把可信平台响应的多个 `Set-Cookie` 值合并到当前内存。缺少 `Domain` 时使用默认域名及其子域，缺少 `Path` 时使用 `/`。`Max-Age` 优先于 `Expires`，非正值删除对应记录，带时区的 `Expires` 统一换算为 UTC 时间戳。修改平台配置会重置这些记录。 |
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

- 使用 `Post(platform=self.platform, ...)` 构造解析结果。共享模型从 `core.models` 导入，常见预期失败使用 `ParseException`。 [模型入口](core/models/__init__.py) · [异常](core/exception.py)
- `Post` 的 `platform` 和内容组件的必填字段支持位置传参，可选字段使用关键字传参，例如 `ImageContent(source, alt="封面")`。 [帖子模型](core/models/post.py) · [内容组件](core/models/content.py)

- 尽量提供来源 URL、标题、作者和适用的时间戳。发布时间使用 Unix 秒，媒体时长使用秒。

- 根据来源内容顺序组装 `Author`、`ImageContent`、`VideoContent` 等组件。视频分集标题、音频曲名和艺人、图片替代文本等已知信息填入对应组件。图文混排使用有序的 `list[Content]`，可同时包含 `TextContent` 和媒体组件。 [内容组件](core/models/content.py)
- 转发、引用和嵌入作品使用 `PostReferenceContent`，按正文顺序放置。`relation` 分别为 `repost`、`quote` 和 `embed`。解析器展开平台响应中的引用链，遇到重复帖子时结束展开。 [帖子模型](core/models/post.py)
- 图片、视频和图文尺寸使用 `dimensions=(width, height)`，单位为像素。宽高都有效时提供尺寸，否则使用 `None`。缺失的标题、正文和简介使用空字符串，缺失的封面使用 `None`。
- 解析阶段返回标题、正文和媒体描述，文件获取由后续媒体加载触发。自定义下载可用 `self.cfg.max_size`（字节）和 `self.cfg.max_duration`（秒）限制资源，临时文件写入 `self.cfg.temp_dir`。

### 媒体来源与下载

- 已有文件使用 `MediaSource.from_path(path)`。自定义下载或转码可用 `MediaSource(download_media)` 包装异步函数。已知媒体直链时可使用 `MediaSource.from_url(media_url, load)`。 [媒体来源](core/models/media.py)

- `MediaSource.url` 记录已知直链，未知时为空字符串。作品页地址填入 `Post.url`。只读的 `MediaSource.path` 不会触发下载，`await content.get_path()` 可取得本地文件。批量加载通过 `content.origin` 标识共享来源。

- 图片、音频、视频和普通文件的下载方法均返回按需加载的 `MediaSource`。普通直链使用 `AiohttpDownloader`。需要提取网页媒体信息、下载 HLS 或用 yt-dlp 转封装时，使用 `YtDlpDownloader`。 [HTTP 下载器](core/downloaders/aiohttp.py) · [yt-dlp 下载器](core/downloaders/ytdlp.py)

- 下载器直接继承 `BaseDownloader`，实现 `download(url, *, backup_urls=())`，并按需实现 `close()`。`backup_urls` 填同一份媒体的备用地址，可包含不同清晰度的版本。下载器先尝试主链接，再按传入顺序尝试备用地址。每个候选都受配置的下载大小限制。超限、空响应或资源不存在时切换地址，临时传输失败可按下载器的重试策略重试。分轨下载分别通过 `video_backups` 和 `audio_backups` 传入候选，启用总大小检查时按两条轨道的实际大小选择可合并的组合。 [下载器接口](core/downloaders/base.py) · [候选切换](core/downloaders/common.py)

- 直链缓存由 `download_http()` 处理。显式提供 `file_name` 时使用指定名称，自动命名时依次采用可识别的 URL 后缀、文件头、响应 `Content-Type` 和 `default_suffix`。 [直链下载](core/downloaders/common.py) · [文件工具](core/utils/media_files.py)

- 下载器专属用例放在 `tests/downloaders/test_<模块名>.py`。直链缓存和备用地址等共用行为在 `test_common.py` 中对各 HTTP 下载器运行同一组用例。 [下载器测试](tests/downloaders/)

- 需要使用 HTTPX 时，可从 `core.downloaders` 导入 `HttpxDownloader` 下载 HTTP(S) 直链。媒体直链需要浏览器指纹时，可使用 `CurlCffiDownloader`，并通过 `impersonate` 选择浏览器，默认值为 `"chrome"`。通过 MeTube 服务下载时，使用 `MetubeDownloader` 提交任务并取回文件。独立下载器都要注册 `close` 回调。 [HTTPX 下载器](core/downloaders/httpx.py) · [curl_cffi 下载器](core/downloaders/curl_cffi.py) · [MeTube 下载器](core/downloaders/metube.py)

- 媒体组件的 `size` 记录解析阶段已知的文件大小，未知时为 `0`。下载完成后，可从 `MediaUpdate.size_bytes` 读取本地文件的实际大小。 [内容模型](core/models/content.py) · [加载结果](core/models/media.py)

- WebUI、命令层和卡片渲染在选定要加载的媒体后，调用 `ParserService.load_media(sources=...)`。该接口控制并发、校验成品文件大小，并产出携带媒体来源、本地路径和文件大小或异常的 `MediaUpdate`。提前结束消费时用 `contextlib.aclosing()` 关闭生成器并释放下载任务。 [媒体加载接口](core/service.py)

### 内容顺序与发送

- 按原文顺序填写 `contents`，包括可下载附件。来源单独提供作品封面时，可通过 `cover` 保留。 [知乎内容顺序示例](core/parsers/zhihu/parser.py)
- 解析阶段保留获取到的完整正文和媒体。来源选择和访问限制属于解析流程，下载限制在加载媒体时执行。聊天中的媒体数量、正文截取、封面显示、附加链接展示和发送格式由发送阶段决定。
- `collection.max_comments` 控制一级评论的请求数量。支持指定条数的平台应将它传入请求，其他平台读取首批结果。设为 `0` 时跳过单独的评论请求。解析器保留正文响应附带的评论，以及评论接口实际返回的评论和楼中楼。
- `collection.fetch_comment_replies` 控制是否发起专门补取楼中楼的后续请求。开关关闭时仍保留已经随正文或评论返回的楼中楼。
- 聊天和 WebUI 共用首批评论采集。聊天发送时截取一级评论，WebUI 首屏按配置显示，滚动到评论区底部时先展开本批剩余评论，再请求下一页。实现了 `get_comment_page()` 的解析器可在首批结果中附带续页位置，WebUI 通过解析任务 ID 和服务端签发的页令牌加载后续评论，按来源评论 ID 去重。
- `CommentThread.state` 描述首批采集后的状态。只有 `more` 携带续页位置，`end` 表示已到末页，`preview_only` 表示当前只提供预览，`retry_first` 表示首批请求失败、可重试。

- 用 `MarkdownContent` 保存包含引用、代码或表格的连续正文，按原文顺序与图片和视频混排。卡片和 Web 预览共用 Markdown 渲染，公式显示 LaTeX 源码。卡片按 Markdown 块分页。聊天和公开服务直接返回 Markdown 源文。 [文章解析](core/utils/article.py) · [Markdown 渲染](core/utils/markdown.py)

- HTML 正文先按媒体位置拆分，再用 `markdownify` 转换各段文字。共享图片提取把原有的替代文字写入 `ImageContent.alt`。平台回调仍可提供媒体组件或已转换的 Markdown 片段。 [共享文章解析](core/utils/article.py)

- 独立的链接和投票使用 `LinkContent` 和 `PollContent`。评论的 `contents` 按展示顺序存放 `TextContent`、`StickerContent`、`ImageContent` 等组件。解析器将平台表情标记拆成贴图组件，普通文字和未识别的标记存为 `TextContent`。只读属性 `text` 拼接文字组件和贴图的 `alt`，供纯文本消息使用。贴图加载失败时也显示 `alt`。设置 `block=True` 可让贴图独立成行。 [内容模型](core/models/content.py) · [评论模型](core/models/post.py)

- 正文与媒体按原文顺序存入 Post.contents。视频组件保存简介和平台 AI 总结，直播间组件保存状态、观看人数和预览图。公开服务从有序内容生成 text 字段。 [内容组件](core/models/content.py)
- 文章段落与图片分别使用 TextContent 和 ImageContent，并按原文顺序排列。图片自带的可见说明存入 ImageContent.description，替代文本存入 alt。公开服务使用 image 项表示图片，带预览图的链接使用 link 项的 preview 字段。 [服务契约](contract/media-parser/__init__.pyi)
- 媒体组件通过 `source` 引用 `MediaSource`。共享同一个来源的组件复用加载结果和已识别的文件格式。`filename` 用于建议下载文件名，加载后提供成品大小和格式，缓存路径由下载器决定。 [媒体来源](core/models/media.py)
- 聊天入口处理会话开关和命令交互。发送器读取信息卡开关和 aiocqhttp 合并转发阈值，按需调用渲染器，再通过聊天适配器发送消息。 [插件入口](main.py) · [发送实现](core/sender.py)

- 信息卡和聊天搜索候选使用本地 Blitz HTML 渲染。发送器从完整帖子选择卡片正文、封面和附件，按原有顺序组装聊天消息。纯简短文本直接发送，富文本和元数据用信息卡。视频在卡片中使用封面预览，可播放文件作为附件发送。图集生成最多九格的预览，原图按来源顺序附发。「附发图片」开启时，已画进信息卡的正文插图也单独发送。 [发送器](core/sender.py) · [信息卡](core/renderer/card_renderer.py) · [搜索候选](core/renderer/search_renderer.py)
- 信息卡按 `send.card_page_height`（默认 5000px，设为 0 关闭）分页。正文超过 `send.card_text_limit`（默认 2000 字）时，卡片仅展示自然断句处截取的前 N 字预览，完整正文（按 1200 字分段）与媒体强制合并转发；达到 `send.markdown_threshold`（默认 5000 字）时，在合并转发后再附发 UTF-8 Markdown 文件。导出保留标题、正文、Markdown 结构和媒体在正文中的位置。视频、音频和文件各组成一条独立消息，组装完成后按消息数判断是否转发并分批。含文件的批次收到明确拒绝后按原顺序逐条重发。Markdown 附件单独发送失败时按顺序分段发送正文。

- 独立的补充说明可直接用普通 `TextContent`。搜索解析器返回纯文本标题，并分别提供副标题、作者、时长和观看量。各展示端使用这些字段排版。 [发送实现](core/sender.py) · [帖子模型](core/models/post.py)

### 聊天卡片模板

默认主题位于 `resources/themes/default/`。`card.html` 和 `card.css` 控制信息卡，`search.html` 和 `search.css` 控制搜索候选。模板使用 Jinja 的 HTML 自动转义，渲染器按 `send.card_page_height` 测量整卡，优先拆出评论区，再分别按内容块分页。调整信息卡模板时，保留 `page` 宏生成的 `page` 和 `block-N` 元素 ID。编辑后重启 AstrBot 加载模板。 [信息卡模板](resources/themes/default/card.html) · [搜索模板](resources/themes/default/search.html)

默认主题对含封面的聊天结果使用三列，WebUI 按可用宽度最多展示四列。混排时，无封面的候选用摘要填充封面区域，只有标题时将标题移到封面区域。两端都在封面左下角显示大于 0 的播放量和点赞量，右下角显示时长。整批结果均未提供封面时，聊天和 WebUI 都用单列文字列表，摘要单独显示。聊天搜索渲染器读取 `search-grid` 元素的实际尺寸决定图片大小。序号选择由 `SearchSelectionManager` 等待 120 秒，超时后结束等待并保留候选消息。 [聊天搜索样式](resources/themes/default/search.css) · [WebUI 样式](views/parser/style.css) · [选择管理器](core/utils/selection.py)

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
    posts = await parser.search("AstrBot", limit=3)
    if posts and (url := posts[0]["url"]):
        post = await parser.parse(url, download_media=True)
        yield event.plain_result(post["title"] or post["text"] or url)
except ServiceUnavailableError:
    yield event.plain_result("万能解析服务当前不可用")
```

| 方法 | 用途 |
| --- | --- |
| `list_platforms()` | 列出已启用的平台及 `supports_search`。 |
| `search(query, *, platform=None, page=1, limit=10)` | 指定平台搜索，或按配置顺序返回首个有结果的平台的候选，类型为 `list[PostResponse]`。`limit` 是请求目标，实际条数由平台的返回决定。 |
| `parse(url, *, platform=None, download_media=False)` | 返回 `PostResponse`，包含帖子元数据、有序正文和媒体、帖子引用，以及可用的评论和图集信息。传入 `download_media=True` 可同时加载媒体、封面、头像和图集配乐。 |

`PostResponse.contents` 为 `None` 时表示正文尚未加载，为 `[]` 时表示正文为空。

`Post.view_count` 保存平台对整篇作品报告的浏览、阅读或播放量。独立统计的嵌入视频播放量随其作品返回。有独立帖子时使用该帖子的 `Post.view_count`，只有内嵌媒体条目时使用 `VideoContent.view_count`。发布时间和更新时间分别使用 `timestamp` 和 `updated_at`，单位为 Unix 秒。作者的 `source_id` 和 `profile_url` 可选，`tags` 按平台提供的顺序返回标签名称。

帖子级互动量使用 `Post.like_count`、`Post.favorite_count` 和 `Post.share_count`。解析器从已有的帖子或搜索响应中读取计数，保留明确的 `0`，缺省或无法解析时使用 `None`。平台提供缩写计数时，换算和保留原文的规则见对应平台说明。公开服务响应省略未知的互动量字段。 [平台说明](PARSERS.md)

公开接口在 `contents` 对应位置用 `kind="post_reference"` 返回 `relation` 和嵌套的 `post`。`kind="markdown"` 保留原 Markdown，`kind="text"` 表示普通文本。图片和视频可带 `width`、`height`，音频可带 `title`、`duration` 和 `transcript`。

视频章节保留标题和起止秒数。字幕轨保留语言、格式、名称、来源和是否为自动字幕，使用 `SubtitleTrack.source` 按需加载。公开接口提供轨道 URL，`download_media=True` 时仍由调用方选择是否获取字幕。

`Post.extra` 保留解析器的备用信息，供插件内部消费。平台专有统计放在 `Post.extra["platform_metrics"]`。评分记录已知的 `value`、`scale` 和 `vote_count`，Steam 评测统计附带请求范围。

`Post.approximate_counts` 按字段名保留近似计数的原始字符串，供信息卡、WebUI 和公开响应使用。投票项使用 `kind="poll"` 返回选项、票数和状态，直播间项使用 `kind="live_room"` 返回状态、观看人数、分区、标签和预览图片。两者都提供 `text` 供纯文本消费端使用。

`Post.device` 保留平台展示的帖子发布设备或客户端名称。存在时，信息卡和 WebUI 将它放在浏览量右侧，公开接口通过 `device` 返回。

有图集时，`galleries` 中的 `start_index`（从 0 开始）和 `item_count` 指向 `contents` 中连续的图集条目。`background_audio` 为共享配乐的媒体对象，`background_start` 为配乐的起播秒数。已获取的评论在 `comments` 中，楼中楼通过 `replies` 返回。评论区随实际展示的评论出现，标题中的数字取平台报告的 `comment_count`，缺失时省略数字。评论的 `source_id` 是自身标识，`reply_id` 是被回复评论的标识，`reply_name` 是该评论作者的显示名。来源未提供的标识为空，可以只返回已知的显示名。

WebUI 详情通过 `cover` 返回帖子封面在媒体列表中的索引。封面与正文共用媒体条目时，页面沿用正文里的位置。

媒体条目的 `media` 和可选的 `cover` 都含 `url`、`path`、`size_bytes` 和 `error`。下载成功时返回本机临时路径，调用方应及时使用。下载失败的条目标记为 `limit` 或 `unavailable`，其余条目仍可使用。调用方可用自己的消息事件发送结果。

媒体对象的 `filename` 是建议下载名，`path` 是本地缓存路径。加载后提供 `size_bytes` 和已识别的 `format`，未知值为 `None`。

插件重载后请重新获取服务句柄。参数无效、平台不可用或链接不受支持时会抛出 `ValueError`，平台报告解析失败时会抛出 `RuntimeError`。接口和返回类型见 [服务契约](contract/media-parser/__init__.pyi)。

## 测试

在 `tests/parsers` 复用 `make_parser`、`http`、`response` 和 `downloader` fixtures。从 `search_url()` 走到 `parse()`，通过模拟 HTML、JSON 或 SDK 响应断言实际生成的结果。为新增的链接类型、回退路径和预期错误补用例。 [共享 fixtures](tests/parsers/conftest.py) · [知乎回归测试](tests/parsers/zhihu/)

```python
import pytest

from data.plugins.astrbot_plugin_parser.core.models import VideoContent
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
    (video,) = (item for item in result.contents if isinstance(item, VideoContent))
    assert video.duration == 12
    downloader.download.assert_called_once_with(video_url, default_suffix=".mp4")
```

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/parsers/test_sample.py
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/parsers/bilibili
python -m pytest -q data/plugins/astrbot_plugin_parser/tests
```

从 AstrBot 根目录运行以下命令查看插件的语句覆盖率和未覆盖行。覆盖率命令使用 AstrBot 开发依赖中的 `pytest-cov`。

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests --cov=data.plugins.astrbot_plugin_parser --cov-report=term-missing
```

解析样本统一维护在 `tests/parsers/cases.toml`，使用 `[平台.场景]` 命名。`url` 填平台支持的原始输入，可以是链接、分享文案或作品号，`desc` 用一句话说明测试目的。新增记录会自动纳入离线匹配测试。B 站分集用例可用 `expected_part` 指定应选中的分集。换链时保留 `desc` 描述的场景特征。 [链接样本](tests/parsers/cases.toml) · [离线匹配测试](tests/parsers/test_cases.py)

可公开访问的链接可加 `live = true`，让同一条记录参与在线冒烟。指定 `media = "video"` 等媒体类型可验证解析结果包含对应内容。默认测试使用离线样本、模拟响应和本地 HTTP 服务。在线冒烟需要可访问上游平台的网络，可按平台或场景筛选。 [在线冒烟测试](tests/test_live_parser.py)

WebUI 输入框旁的「测试链接」菜单列出 `cases.toml` 中当前平台的样例。点击样例会用当前平台的配置在线解析。 [链接样本](tests/parsers/cases.toml)

```bash
python -m pytest -q data/plugins/astrbot_plugin_parser/tests/test_live_parser.py --live-parser -k bilibili
python -m pytest -q "data/plugins/astrbot_plugin_parser/tests/test_live_parser.py::test_live_parser[bilibili.shared_part]" --live-parser
```
