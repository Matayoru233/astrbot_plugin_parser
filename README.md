<div align="center">

![:name](https://count.getloli.com/@astrbot_plugin_parser?name=astrbot_plugin_parser&theme=minecraft&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# astrbot_plugin_parser

_✨ 万能解析 ✨_

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.30.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)

</div>

## 📖 介绍

万能解析器致力于解析各大媒体平台的链接，这是插件当前版本内置解析器的适配矩阵：

视频和图文按平台可独立分享的内容形态标注。实况指实况照片解析，评论指评论区正文解析。搜索指插件的关键词搜索能力，登录指插件的扫码登录能力。

**图例**　✅ 插件已支持 · ❌ 插件尚未适配 · 🚫 平台暂无此类内容形态

| 平台 | 视频 | 图文 | 实况 | 评论 | 搜索 | 登录 | 备注 |
| --- | :---: | :---: | :---: | :---: | :---: | :---: | --- |
| B站 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 能力适配首选平台。支持带实况短片地址的图文及视频、动态、专栏评论 |
| 抖音 | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | 登录时不一定可用；限时日常需登录 Cookie。直播仅展示房间信息 |
| 快手 | ✅ | ✅ | 🚫 | ✅ | ❌ | ❌ | 支持短链和移动端作品分享链接 |
| 小红书 | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | 笔记支持评论预览；登录后可消除水印；自动清理正文话题标记 |
| 小黑盒 | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | 支持公开帖子评论、仅发送视频与长文分段转发 |
| 微博 | ✅ | ✅ | ✅ | ✅ | ❌ | ✅ | 支持长文及图片与视频混排。评论中的实况照片展示静态封面 |
| 知乎 | ✅ | ✅ | 🚫 | ✅ | ❌ | ✅ | 支持文章、回答和问题的评论。登录时不一定可用 |
| QQ空间 | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ | 通过 OneBot 获取 Cookie |
| 微信视频号 | ✅ | ❌ | 🚫 | ❌ | ❌ | ✅ | 短链需腾讯元宝登录态 |
| 微信公众号 | ❌ | ✅ | 🚫 | ❌ | ❌ | ❌ |  |
| 腾讯频道 | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ | 支持公开帖子直链和 QQ 分享卡片 |
| 贴吧 | ✅ | ✅ | 🚫 | ✅ | ❌ | ✅ | 预览首帖和首页跟帖 |
| 番茄小说 | 🚫 | ❌ | 🚫 | ❌ | ❌ | ❌ | 仅展示作品信息和封面 |
| V2EX | 🚫 | ✅ | 🚫 | ❌ | ❌ | ❌ | 仅主帖 |
| Linux DO | 🚫 | ✅ | 🚫 | ✅ | ❌ | ❌ | 解析主题首帖和随主题返回的跟帖 |
| TapTap | ✅ | ✅ | 🚫 | ✅ | ❌ | ❌ | 支持公开动态和探索帖 |
| 虎扑 | ✅ | ✅ | 🚫 | ✅ | ❌ | ❌ | 预览主帖和首批回帖 |
| 博客园 | 🚫 | ✅ | 🚫 | ❌ | ❌ | ❌ |  |
| 今日头条 | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ |  |
| 米游社 | ✅ | ✅ | 🚫 | ✅ | ❌ | ❌ | 支持公开帖子及其评论、原神千星奇域关卡 |
| 微视 | ✅ | 🚫 | 🚫 | ❌ | ❌ | ❌ | 公开视频分享链接 |
| 豆瓣 | 🚫 | ✅ | 🚫 | ✅ | ❌ | ❌ | 电影、图书条目预览与公开小组帖。评论覆盖小组帖 |
| Acfun | ✅ | ✅ | 🚫 | ❌ | ✅ | ❌ |  |
| CPP | 🚫 | ✅ | 🚫 | ❌ | ❌ | ❌ | 未登录的展品仅返回封面 |
| Pixiv | 🚫 | ✅ | 🚫 | ❌ | ❌ | ❌ | R18 内容已被限制 |
| NGA | 🚫 | ✅ | 🚫 | ❌ | ❌ | ❌ | 登录可见内容需要 Cookie |
| Steam | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ | 商店页 |
| CSDN | ❌ | ✅ | 🚫 | ❌ | ❌ | ❌ |  |
| GitHub | 🚫 | ❌ | 🚫 | ❌ | ❌ | ❌ | 仅预览公开仓库主页 |
| Gitee | 🚫 | ❌ | 🚫 | ❌ | ❌ | ❌ | 公开仓库和 Issue 预览 |
| GitLab | 🚫 | ❌ | 🚫 | ❌ | ❌ | ❌ | GitLab.com 公开项目和 Issue 预览 |
| Tiktok | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ | 海外抖音 |
| Instagram | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ |  |
| X | ✅ | ✅ | 🚫 | ❌ | ❌ | ❌ | FxTwitter 为主，vxtwitter / XDown 兜底 |
| YouTube | ✅ | ❌ | 🚫 | ❌ | ❌ | ❌ |  |
| Metube | ✅ | 🚫 | 🚫 | 🚫 | ❌ | ❌ | 需独立服务；启用后接管YouTube |

> 评论预览读取平台返回的首批内容。部分评论接口需要登录态，平台暂未返回评论时仍可预览正文。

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

| 配置项 | 说明 |
| --- | --- |
| 解析器 | 添加平台及调整各平台的解析选项。通过「平台管理」切换启用状态或保存 Cookie 即时生效。首次初始化默认启用 B 站、抖音、快手、小红书、小黑盒、微博、知乎、微信公众号和 GitHub。 |
| 解析白名单、解析黑名单 | 限制自动解析的会话范围。白名单留空时允许各会话触发，黑名单中的会话仍会被拦截。 |
| 艾特触发、引用解析 | 开启「艾特触发」后，群聊需 @ 机器人才能触发解析。开启「引用解析」后，可引用含链接的消息触发解析。 |
| 引用卡片不唤醒 | 默认开启。群友引用机器人发出的卡片消息（视频/链接等）评论时，QQ 引用自动补上的 @ 不算唤醒，机器人不会抢答；引用普通图片、文字消息或直接 @ 机器人仍正常响应。需宿主端已应用引用卡片唤醒补丁。 |
| 卡片搜索兜底 | 官方 QQ 机器人收到的 B 站分享卡片常常只带标题、没有链接。开启后（默认）会按卡片标题搜索 B 站，仅当搜索结果标题与卡片标题完全一致时才解析，否则静默放弃，不会误发其他视频。 |
| 评论展示数量 | 对矩阵中支持评论的内容生效，默认最多展示 3 条一级评论，设为 `0` 可关闭。评论接口暂不可用时仍会展示正文。 |
| 资源最大大小（MB）、资源最大时长（分钟） | 限制媒体下载，默认分别为 90 MB 和 15 分钟。 |
| 渲染信息卡、卡片文字上限、转发阈值 | 信息卡默认开启，支持 HEIC 配图（需安装可选依赖 pillow-heif）。正文超过卡片文字上限（默认 2000 字）时卡片只做预览，完整正文按 1200 字分段后与图片按原文顺序合并转发。使用 OneBot v11 时，连续使用默认转发策略的发送组达到阈值后合并转发。 |
| 代理地址、使用代理 | 在「网络配置」填写代理地址，再到需要走代理的平台开启「使用代理」。代理地址留空时直连；配置代理时若下载连接失败，会自动直连重试一次。 |

## ⌨️ 使用说明

### 命令表

|   指令   |         权限          |        说明        |
| :------: | :-------------------: |  :---------------: |
| `开启解析` |      ADMIN            |     开启当前会话的解析功能      |
| `关闭解析` |      ADMIN            |    关闭当前会话的解析功能      |
| `找片 <关键词>` | 所有人 | 通用搜索依平台顺序试搜 |
| `{平台名}找片 <关键词>`... | 所有人 | 例如`B站找片 <关键词>`只在B站平台搜索 |
| `扫码登录 <平台>` | ADMIN | 例如使用 `扫码登录 小黑盒` 发起登录。 |

### WebUI

本插件已支持面板操作，方便使用和快速测试，在 AstrBot 控制台打开「万能解析」插件页即可体验。

解析结果下方会显示平台返回的评论和回复。点击评论配图可以查看大图。插件设置中的「评论展示数量」控制预览条数，设为 `0` 可关闭。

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
   - 官方 QQ 的 B 站分享卡片取不到链接时，按卡片标题搜索对应平台并精确匹配标题，匹配成功才继续  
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
   - 生成统一的 `ParseResult` 数据结构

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

## 📝 更新日志

完整版本记录见 [CHANGELOG.md](CHANGELOG.md)。当前版本 `v2.2.7-fork.2` 主要更新：

- 支持解析抖音限时日常（需登录 Cookie），卡片支持 HEIC 配图与更完整的字体回退
- X 解析增加 vxtwitter / XDown 备用源，代理连接失败时自动直连重试
- 新增「引用卡片不唤醒」开关，引用机器人卡片不再被自动 @ 唤醒
- 小黑盒支持仅发送视频与长文分段转发，B站图文动态、小红书话题、网易云音质顺序等修复

---

## 🧩 扩展

- Star 这个项目！（点右上角的星星，感谢支持！）
- 提交 Issue 报告问题
- 提出新功能建议
- 提交 Pull Request 改进代码

新增或维护解析器时，可从开发指南查看代码示例、注册与配置步骤、平台登录接口和测试写法。 [解析器开发指南](DEVELOPMENT.md)

## 🎉 致谢

- 本项目初始版本改自 [nonebot-plugin-parser](https://github.com/fllesser/nonebot-plugin-parser) 插件，如果想支持 parser 生态，可以给原仓库点个Star!
- 同样感谢 Parser Lite 提供的部分参考。[nonebot-plugin-parser-lite](https://github.com/sokoko-org/nonebot-plugin-parser-lite)

## ⚠️ 注意事项

- 音乐平台解析和点歌可使用插件市场中的聚合点歌插件。它支持网易云音乐、QQ 音乐、酷狗音乐、酷我音乐、汽水音乐和其他多种聚合音源。[astrbot_plugin_music](https://github.com/Zhalstar/astrbot_plugin_music)
- 公共 API 需要 AstrBot 4.30.4 或更新版本，启用「万能解析」后即可使用。 [开发指南](DEVELOPMENT.md#插件-api)
- 解析抖音限时日常需要在「平台管理」配置含登录态的抖音 Cookie；作品仅提供 HEIC 图源时，安装 requirements 中的可选依赖 `pillow-heif` 后卡片才能插图。
- 「引用卡片不唤醒」依赖宿主端唤醒检查补丁；升级 AstrBot 后需重新应用补丁，否则开关只记录卡片消息 ID，不影响正常解析。
- 如果想第一时间得到反馈的可以来作者的插件反馈群（QQ群）：460973561（不点star不给进）
