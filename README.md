<div align="center">

![:name](https://count.getloli.com/@astrbot_plugin_parser?name=astrbot_plugin_parser&theme=minecraft&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# astrbot_plugin_parser

_✨ 万能解析 ✨_

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.29.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)

</div>

## 📖 介绍

万能解析器致力于解析各大媒体平台的链接，这是当前版本的适配矩阵：

**图例**　✅ 插件已支持 · ❌ 插件未适配 · 🚫 平台无此类内容 · ✅* 需登录态 · ✅† 支持实况图 · — 无需登录

| 平台 | 视频 | 图文 | 评论区 | 搜索 | 扫码登录 | 备注 |
| --- | :---: | :---: | :---: | :---: | :---: | --- |
| B站 | ✅ | ✅† | ✅ | ✅ | ✅ | 部分高清画质需登录 |
| 抖音 | ✅ | ✅† | ✅ | ✅* | ✅ | 直播仅展示房间信息 |
| 快手 | ✅ | ✅† | ✅ | ✅* | ❌ | 搜索需网页版 Cookie |
| 小红书 | ✅ | ✅† | ✅ | ❌ | ✅ | |
| 小黑盒 | ✅ | ✅† | ✅ | ❌ | ✅ |  |
| 微博 | ✅ | ✅† | ✅ | ✅ | ✅ | 游客可搜首页，后续页需登录 |
| 知乎 | ✅ | ✅* | ✅* | ❌ | ✅ | 容易触发风控 |
| QQ空间 | ✅ | ✅ | ✅ | 🚫 | — | 可通过 OneBot 自动获取登录态 |
| 视频号 | ✅* | ✅* | ❌ | ❌ | ✅ | 短链需腾讯元宝登录态 |
| 公众号 | ✅ | ✅ | ❌ | ❌ | — |  |
| 腾讯频道 | ✅ | ✅ | ✅ | ✅ | — | 搜索公开帖子 |
| 微视 | ✅ | 🚫 | ✅ | ❌ | — | 评论取首批一级回复 |
| 贴吧 | ✅* | ✅* | ✅* | ✅ | ✅ |  |
| 番茄小说 | 🚫 | ❌ | ❌ | ❌ | — | 作品与章节信息预览 |
| 红果 | ✅ | ❌ | ✅ | ❌ | — | 视频限官网游客可播放的分集，评论取官网分集页预览 |
| 今日头条 | ✅ | ✅ | ✅ | ✅ | — | 搜索公开图文；仅展示一级评论 |
| 豆瓣 | 🚫 | ✅ | ✅ | ✅ | — |  |
| Acfun | ✅ | ✅ | ✅ | ✅ | — |  |
| CPP | 🚫 | ✅ | ✅ | ✅ | ❌ | 一些展品需要登录 |
| Pixiv | 🚫 | ✅ | ✅ | ✅ | — | R18 内容已被限制 |
| 老福特 | ✅ | ✅ | ✅ | ✅ | — | 画师圈子的平台，按标签搜索 |
| NGA | 🚫 | ✅ | ✅ | ✅ | — | 搜索限指定版块近期标题 |
| TapTap | ✅ | ✅ | ✅ | ✅ | — | 搜索社区动态和视频帖 |
| 酷安 | 🚫 | ✅ | ✅ | ❌ | — | 公开动态和评论首屏经酷安 1s 读取 |
| 米游社 | ✅ | ✅ | ✅ | ✅ | — |  |
| 虎扑 | ✅ | ✅ | ✅ | ✅ | — | |
| CSDN | 🚫 | ✅ | ✅ | ✅ | — | 仅展示一级评论 |
| 博客园 | ✅ | ✅ | ❌ | ❌ | — |  |
| LinuxDO | 🚫 | ✅* | ✅* | ❌ | ❌ | 首帖和随主题返回的跟帖 |
| GitHub | 🚫 | ❌ | ❌ | ✅ | — | 公开仓库主页预览 |
| Gitee | 🚫 | ❌ | ❌ | ✅ | — | 公开仓库和 Issue 预览 |
| GitLab | 🚫 | ❌ | ❌ | ✅ | — | 公开项目和 Issue 预览 |
| Tiktok | ✅ | ✅ | ❌ | ❌ | — | 海外抖音 |
| Instagram | ✅* | ✅* | ❌ | ❌ | ❌ | Stories 需要 Cookie |
| X | ✅ | ✅ | ✅ | ❌ | — | 通过 FxTwitter 解析，评论取首批 |
| YouTube | ✅* | ❌ | ❌ | ✅ | ❌ | 部分视频需要 Cookie |
| Metube | ✅ | 🚫 | 🚫 | ❌ | — | 需独立服务；启用后接管YouTube |
| V2EX | 🚫 | ✅ | ❌ | ✅ | — | 搜索经 SoV2EX 索引；仅主帖 |
| Steam | ✅ | ✅ | ✅ | ✅ | — | 商店游戏搜索、商店页及玩家评测 |
| Telegram | ✅ | ✅ | ❌ | ❌ | ✅ | >10MB 视频与私密频道需配置 Telethon |
| 网易云音乐 | 🚫 | 🚫 | ❌ | ❌ | — | 单曲音频下载、交互式音质询问、歌单/分享卡片（fork 定制） |
| QQ 音乐 | 🚫 | 🚫 | ❌ | ❌ | — | 单曲音频下载、交互式音质询问、分享卡片（fork 定制） |

> 视频和图文按平台可独立分享的内容形态标注。评论指评论区正文解析。搜索指插件的关键词搜索能力。

---

## 🎨 效果图

插件默认启用 PIL 实现的通用媒体卡片渲染，效果图如下

<div align="center">

<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/9_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/4_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_2_pic.png" width="160" />

</div>

---

## 💿 安装

直接在astrbot的插件市场搜索`万能解析`，点击安装，等待完成即可

## ⚙️ 配置

安装后，直接发送已启用平台的链接即可解析。需要启用其他平台或登录时，在 AstrBot 控制台打开「万能解析」→「平台管理」。登录方式依平台而定，可扫码或填写 Cookie。各平台的登录要求见[适配矩阵](#-介绍)。

默认启用 B 站、抖音、快手、小红书、小黑盒、微博、知乎、公众号、红果、GitHub、网易云音乐和 QQ 音乐。其中红果、网易云音乐、QQ 音乐按 fork 需求默认开启，可在「平台管理」中关闭。

| 想调整什么 | 在插件设置里找 |
| --- | --- |
| **哪些会话会自动解析** | 「自动解析」里的白名单、黑名单和「艾特触发」。只想关闭当前会话时，管理员可发送 `关闭解析`。 |
| **多取几条评论或搜索结果** | 「内容采集」。默认请求目标为 5 条一级评论，聊天搜索候选卡每页默认最多展示 18 条。评论设为 `0` 时跳过独立评论请求，聊天也省略评论正文。需要额外请求楼中楼时，再开启「补取楼中楼」。 |
| **聊天里发原媒体还是带信息卡** | 「发送策略」→「单媒体发送方式」。默认「智能发送」，按内容决定是否生成信息卡。想少发消息选「仅发媒体」，想保留更多作品信息选「完整展示」。 |
| **信息卡里的正文图片想单独保存** | 「发送策略」→「附发图片」，默认关闭。开启后，发送信息卡时同时附发正文图片。 |
| **大文件下载不了，或平台需要代理** | 「网络下载」可调整下载限制，默认单个媒体 90 MB、音视频 15 分钟。使用代理时，同时填写「代理地址」并在对应「解析器」中开启「使用代理」。 |
| **想把外语帖子和评论翻成中文** | 「翻译」。默认关闭；先打开「启用翻译」总开关，再选择 AstrBot 已配置的对话提供商（留空使用当前默认主模型）和目标语言。翻译可单独开启「启用翻译回退」，在「回退模型列表」中按顺序添加备用对话提供商（不跟随主聊天回退配置），并设置「回退轮数」（默认 3，0 表示不回退）；全部失败才保留原文。WebUI 可点击「翻译」按需调用模型，信息卡自动翻译可单独开启。密钥沿用各提供商已有配置。 |

各选项的适用范围和其他设置见插件配置页的提示。平台专属行为见[解析器说明](PARSERS.md)。

## ⌨️ 使用说明

### 命令表

|   指令   |         权限          |        说明        |
| :------: | :-------------------: |  :---------------: |
| `开启解析` |      ADMIN            |     开启当前会话的解析功能      |
| `关闭解析` |      ADMIN            |    关闭当前会话的解析功能      |
| `找片 <关键词>` | 所有人 | 通用搜索依平台顺序试搜 |
| `{平台名}搜索 <关键词>` | 所有人 | 例如 `B站搜索 <关键词>` 只在 B 站搜索 |
| `扫码登录 <平台>` | ADMIN | 例如使用 `扫码登录 小黑盒` 发起登录。 |

带英文字母的平台命令支持原写法和全小写，例如 `GitHub搜索` 和 `github搜索`。

聊天中可发送 `页2`、`页3` 等查看同一平台的其他搜索页。可回复当前页的一个序号，也可用空格分隔多个序号，例如 `3 1 2`。结果按输入顺序发送，重复序号只处理一次。选择时限为 120 秒，超时后候选消息保留。

### WebUI

本插件已支持面板操作，方便使用和快速测试，在 AstrBot 控制台打开「万能解析」插件页即可体验。

<p align="center">
  <img width="43%" alt="WebUI 展示图 1" src="https://github.com/user-attachments/assets/d8a4869d-7f4e-4218-8450-a0ca3202fffb" />
  <img width="54%" alt="WebUI 展示图 2" src="https://github.com/user-attachments/assets/6d4cfd36-9eb5-4070-aa4c-f9c73dceb013" />
</p>

---

## 🧠 插件工作流程

当插件运行后，每一条消息的处理流程如下：

1. **消息接收**  
   监听所有消息事件，获取消息链与原始文本内容  
   - 支持普通文本、链接、卡片（Json 组件）

2. **基础过滤**  
   - 跳过已被禁用的会话  
   - 跳过空消息  
   - 若消息首段为 `@` 且目标不是本 Bot，则不解析

3. **链接提取与匹配**  
   - 若为卡片消息，先从 Json 中提取 URL  
   - 使用「关键词 + 正则」双重匹配，定位对应解析器  
   - 开启卡片搜索兜底后，如果卡片没有可用链接但能识别来源和标题，就在来源平台按标题搜索，精确匹配后继续解析
   - 未匹配到解析规则则直接退出

4. **仲裁判定（Emoji Like Arbiter）**  
   - 仅在 `aiocqhttp` 平台生效  
   - 通过固定表情进行 Bot 间仲裁  
   - 未胜出的 Bot 自动放弃解析

5. **防抖判定（Link Debouncer）**  
   - 对同一会话内的相同链接进行时间窗口限制  
   - 命中防抖规则则跳过解析，避免短时间重复处理

6. **内容解析**  
   - 调用对应平台解析器获取媒体信息  
   - 生成统一的 `Post` 数据结构

7. **媒体下载与消息构建**  
   - 下载视频 / 图片 / 音频 / 文件  
   - 根据配置决定音频发送方式
   - 可按配置提示下载失败项

8. **卡片渲染（可选）**
   - 在非简洁模式或无直传媒体时生成媒体卡片
   - 使用 PIL 渲染并缓存图片

9. **消息合并与发送**  
    - 当消息段数量超过阈值时自动合并为转发消息
    - 最终将结果发送到对应会话

---

## 🧩 扩展

- Star 这个项目！（点右上角的星星，感谢支持！）
- 提交 Issue 报告问题
- 提出新功能建议
- 提交 Pull Request 改进代码

新增或维护解析器时，可从文档中获取一些帮助： 
- 开发指南见 [解析器开发指南](DEVELOPMENT.md)
- 代理开发规则见 [AGENTS.md](AGENTS.md)。
- 解析器说明见 [解析器说明](PARSERS.md)。

## 🎉 致谢

- 本项目初始版本改自 [nonebot-plugin-parser](https://github.com/fllesser/nonebot-plugin-parser) 插件，如果想支持 parser 生态，可以给原仓库点个Star!
- 同样感谢 Parser Lite 提供的部分参考。[nonebot-plugin-parser-lite](https://github.com/sokoko-org/nonebot-plugin-parser-lite)

## ⚠️ 注意事项

- 音乐平台解析和点歌可使用插件市场中的聚合点歌插件。它支持网易云音乐、QQ 音乐、酷狗音乐、酷我音乐、汽水音乐和其他多种聚合音源。[astrbot_plugin_music](https://github.com/Zhalstar/astrbot_plugin_music)
- 公共 API 需要 AstrBot 4.30.4 或更新版本，启用「万能解析」后即可使用。 [开发指南](DEVELOPMENT.md#插件-api)
- 如果想第一时间得到反馈的可以来作者的插件反馈群（QQ群）：460973561（不点star不给进）
