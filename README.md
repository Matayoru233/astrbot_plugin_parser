
<div align="center">

![:name](https://count.getloli.com/@astrbot_plugin_parser?name=astrbot_plugin_parser&theme=minecraft&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# astrbot_plugin_parser

_✨ 万能解析器 ✨_

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-4.29.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)
[![本分支](https://img.shields.io/badge/%E6%9C%AC%E5%88%86%E6%94%AF-Matayoru233-lightgrey)](https://github.com/Matayoru233)

</div>

## 📖 介绍

万能解析器致力于解析各大媒体平台的链接，这是插件当前版本内置解析器的适配矩阵（`—` 表示当前内置实现已禁用）：

| 平台 | 触发的消息形态 | 视频 | 图集 | 音频 | 备注 |
| --- | --- | :---: | :---: | :---: | --- |
| B站 | `av` / `BV` / `bmBV`、视频/动态/直播/收藏夹/专栏/Opus 链接、短链 | ✅ | ✅ | ✅ | `bmBV` 提取音频；多 P 视频可在编号后指定分 P；支持关键词搜索 |
| 网易云音乐 | 歌曲链接、`/mv`、`/event`、`163cn.tv` 短链、`fn.music.163.com` 分享页 | ✅ | ✅ | ✅ | 支持歌曲、MV、Mlog、笔记；音频以文件形式发送；音质可选 128k / 192k / 320k / 无损；部分资源受版权或登录态限制 |
| QQ 音乐 | `c6.y.qq.com` 分享短链、`songDetail` / `playsong` 歌曲页、`mv` MV 页 | ✅ | ❌ | ✅ | 歌曲与 MV；音质可选 128k / 320k / 无损 / 母带（单曲 140MB+）；会员曲与无损音质需填入已开通绿钻的 Cookie |
| 抖音 | 分享短链、电脑端链接、`aweme_id:作品ID` | ✅ | ✅ | ❌ | 支持视频与图文作品，部分内容需要 Cookie；支持关键词搜索（搜索需配置 Cookie） |
| 快手 | 标准链接、`v.kuaishou.com` 短链、`chenzhongtech.com` 链接 | ✅ | ✅ | ❌ | 支持视频与图集，登录态可提高解析成功率 |
| 小红书 | 标准链接、`xhslink.com` / `xhslink.cn` 短链、卡片 | ✅ | ✅ | ❌ | 支持视频笔记与图文笔记，建议配置 Cookie |
| 小黑盒 | 社区帖子、分享链接、游戏详情链接/卡片 | ✅ | ✅ | ❌ | 支持图文混排；可配置正文、原图和视频发送方式 |
| 微博 | 博文、视频、`show`、文章及分享链接 | ✅ | ✅ | ❌ | Cookie 可提升受限内容和登录态页面的可用性 |
| 知乎 | 专栏、问题、回答、想法链接/卡片 | ✅ | ✅ | ❌ | 解析正文中的图片和视频，登录态可改善受限页面访问 |
| A站 | `ac` 号、稿件链接、社区动态链接 | ✅ | ✅ | ❌ | 支持动态正文和图片，以及 HLS 视频下载，Cookie 为可选项 |
| CPP | `icp.red` 短链、展品 `/d/`、图文 `/w/` 链接 | ❌ | ✅ | ❌ | 未登录时展品试阅会退化为仅封面；正文显示长度可配置 |
| Pixiv | 插画、漫画、小说链接，或 `pid` / `pixivid` 加作品 ID | ❌ | ✅ | ❌ | 默认仅支持非限制级作品，可在配置中手动开启 `允许解析 R18/R18G`（需配合开启权限的 Cookie）；插画与漫画一张卡，小说分「原文 / 译文」两张卡；标签保留原文并高亮；支持动图、漫画 PDF 和小说文本。需要代理 |
| NGA | `ngabbs.com` / `nga.178.com` / `bbs.nga.cn` 主题链接 | ❌ | ✅ | ❌ | 返回主题首帖文本与图片；登录可见内容需要 Cookie |
| QQ空间 | `h5.qzone.qq.com/ugc/share`、`mobile.qzone.qq.com/l` 公开分享链接/卡片 | ✅ | ✅ | ❌ | 默认关闭。通过已连接的 OneBot 获取 Cookie，支持手填备用和公开页回退 |
| 微信视频号 | `weixin.qq.com/sph` 短链、带 `token`/`eid` 的预览长链 | ✅ | ❌ | ❌ | 短链需要腾讯元宝 Cookie；预览长链自带凭证时可直接解析 |
| Tiktok | 标准链接、`vt.tiktok.com` / `vm.tiktok.com` 短链 | ✅ | ✅ | ❌ | 照片集使用图文接口解析，失败时会在视频与图文路径间回退 |
| Instagram | `p` / `reel` / `reels` / `tv` / `share` 链接 | ✅ | ✅ | ❌ | 支持帖子、图集和 Reels；Cookie 可提高私有或受限内容成功率 |
| X | `x.com` 帖子链接（兼容旧域名） | ✅ | ✅ | ❌ | fxtwitter / vxtwitter / xdown 多源回退；可配置翻译，含外文时自动翻译并标注 |
| YouTube | 视频、Shorts、`youtu.be` 短链；`ym` + 链接 | ✅ | ❌ | ✅ | 普通链接下载视频；`ym` 前缀提取音频。Cookie 选填 |
| Metube | YouTube 视频、Shorts、`youtu.be` 短链 | ✅ | ❌ | ❌ | 需要独立 Metube 服务；启用后接管 YouTube 视频路由，`ym` 音频仍由 YouTube 解析器处理 |

> **本分支说明**
>
> 这是基于上游 v2.1.1 的个人修改版，代码结构已与上游对齐（ParserService + WebUI）。
> 相对上游补充了：QQ 音乐歌曲与 MV、网易云歌曲 / MV / Mlog / 笔记、AcFun 动态、X（推特）多源与翻译、
> Pixiv 卡片与翻译；抖音搜索补充 `a_bogus` 签名与真实 `msToken`，避免关键词搜索被风控拦下；
> 卡片改为统一的「有正文或图片就出卡」，不再由各平台各自判断。
>
> 已实测可用的卡片平台共 16 个：小黑盒、B 站、CPP、QQ 空间、AcFun、抖音、快手、网易云、NGA、TikTok、X、微博、小红书、微信视频号、知乎、QQ 音乐（MV）。
> 另有 Pixiv 使用同一套卡片（标题、简介译文、标签与链接高亮），待实测。
>
> 暂未验证或已知不输出卡片：Instagram、YouTube。
>
> **这几个平台为什么没验证**：作者的账号 cookies 已被平台风控，无法跑通完整解析链路。
> 这类平台风控普遍较严，**Instagram 更是会直接踢出登录态并要求修改密码**。
> 因此强烈建议：**不要用主力账号的 cookies 做测试**，请使用小号或临时账号。
>
> - 上游仓库：[Zhalstar/astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)
> - 本分支：[astrbot_plugin_parser-dev](https://github.com/Matayoru233/astrbot_plugin_parser/tree/astrbot_plugin_parser-dev)（当前版本 v2.1.1-fork.3）
> - 旧版：[v1.6.24](https://github.com/Matayoru233/astrbot_plugin_parser/releases/tag/v1.6.24)（已存档，可随时回退）
> - `main` 分支与上游 v2.1.1 保持一致，不含本分支的改动
>
> 分支内的版本号标记为 v2.1.1-fork.3，仅用于区分个人改动，不代表上游发行版本。

本插件目标：凡是链接皆可解析！尽请期待更新（如果可以,请提交PR）

---

## 🎨 效果图

插件使用 PIL 渲染通用媒体卡片。大部分平台统一为「卡片 + 媒体」两段输出：
卡片承载作者、时间、平台 logo、标题、正文与封面，媒体（图片或视频）随后单独发送。

卡片由配置项「发送 → 渲染信息卡」统一控制：

- 开关打开：有正文、有图片、或有单条视频/音频即出卡
- 开关关闭：一律不出卡，按上游的简洁模式发送
- 正文为空的纯图片作品会补一句「（本条作品没有文字，共 N 张图片）」
- 分页图集等多组结果只在首组出卡，不会重复渲染

效果图如下

<div align="center">

<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/9_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/4_pic.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_video.png" width="160" />
<img src="https://raw.githubusercontent.com/fllesser/nonebot-plugin-parser/refs/heads/resources/resources/renderdamine/repost_2_pic.png" width="160" />

</div>

---

## 💿 安装

直接在astrbot的插件市场搜索astrbot_plugin_parser，点击安装，等待完成即可

## ⚙️ 配置

请在 AstrBot 的插件配置面板查看并修改。

### 音质选择

QQ 音乐与网易云音乐的音质差异很大（128k 到母带 140MB+），默认交给转发者决定：

1. 识别到歌曲后先回一条选择提示

   > 🎵 オドループ - Poppin'Party
   > 请选择音质（30 秒内回复数字或关键词）：
   > 1. 标准 128k
   > 2. 高品质 320k
   > 3. 无损 FLAC
   > 4. 母带 Hi-Res

2. 发起人回复数字（如 `3`）或关键词（如 `无损`）后开始下载，其他人回复无效
3. 超时未选按「音质偏好」的默认档发送；发起人再发新链接时，上一次的选择自动作废

| 配置项 | 位置 | 默认 | 说明 |
|---|---|---|---|
| 解析前询问音质 | 平台配置 → 网易云 / QQ 音乐 | 开启 | 关闭后直接按「音质偏好」发送 |
| 音质偏好 | 平台配置 → 对应站点 | 高品质 320k | 超时或关闭询问时使用，拿不到会自动降级 |
| 音质选择超时（秒） | 发送设置 | 30 | 可调 5–120 秒 |

> ⚠️ 母带单曲 140MB 以上，下载与上传都慢。需要用母带时请先把「资源最大大小」调到 200 以上。


## ⌨️ 使用说明

### 命令表

|   指令   |         权限          |        说明        |
| :------: | :-------------------: |  :---------------: |
| 开启解析 |      ADMIN            |     开启当前会话的解析功能      |
| 关闭解析 |      ADMIN            |    关闭当前会话的解析功能      |
| 解析登录 搜索词 | ADMIN | 按平台名或展示名查找并登录平台 |
| 解析搜索 平台 关键词 | USER | 搜索视频候选，回复序号直接解析 |

搜索词支持部分匹配，忽略英文字母大小写。B 站解析启用后，发送 `解析登录 B站` 或 `解析登录 bili` 可发起扫码登录。省略搜索词时默认搜索 `bili`。若匹配到多个平台，机器人会列出候选项。

### 视频搜索

```text
解析搜索 抖音 周杰伦
```

- 目前支持 **B站** 与 **抖音**，平台名可写中文展示名或英文名（`bili` / `douyin`）
- 返回一张候选图（封面 + 标题 + 作者 / 时长），**60 秒内回复序号**即可解析对应视频，其他人回复无效；超时需重新发送命令
- 候选数量取平台配置里的「搜索结果数量」（默认 18，抖音上限 15）
- 抖音单次最多返回 **15 条**：接口 `count` 大于 15 时会退化成无关推荐，插件已自动封顶；搜索需要配置抖音 Cookie
- 抖音搜索内置 `a_bogus` 签名与真实 `msToken` 换取，不需要额外安装浏览器或 Node

### WebUI

本插件已支持面板操作，方便使用和快速测试，在 AstrBot 控制台打开「万能解析器」插件页即可体验。

- **输入框按内容判断动作**：粘贴链接、分享文案或 `BV` / `av` / `ac` / `pid` 之类的编号时，回车即解析；输入纯关键词且当前平台支持搜索时，回车即搜索，也可以点右侧的「解析」「搜索」按钮
- **输出模式**：普通模式只列文本与媒体；卡片模式会在结果标题下方先给出卡片预览图，卡片被截断时，完整图文仍按原文顺序列出
- **平台栏**：顶部切换解析平台，右侧按钮可发起扫码登录
- **测试链接**：下拉里内置各平台示例链接，点一下即可填入并解析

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
   - 由「渲染信息卡」开关统一控制：打开后有正文或媒体即出卡  
   - 使用 PIL 渲染并缓存图片，渲染失败时降级为纯媒体发送

9. **消息合并与发送**  
    - 当消息段数量超过阈值时自动合并为转发消息  
    - 最终将结果发送到对应会话

---

## 🧩 扩展

新增或维护解析器时，可从开发指南查看代码示例、注册与配置步骤、平台登录接口和测试写法。 [解析器开发指南](DEVELOPMENT.md)

### Pixiv 小说卡片

小说按「原文卡 → 译文卡 → txt 文件」发送，避免把两种语言挤在一张卡里：

- 原文卡与译文卡各自显示简介与标签；标签不翻译，渲染为蓝色
- 上限取 Pixiv 解析器里的「卡片正文上限」（默认 2000 字，设为 0 不限制）
- 超出上限的部分按 1200 字切片，合并转发在卡片之后
- 小说正文始终以 txt 文件发送（原文），不放进卡片

插画与漫画仍然只发一张卡（译文在上、原文在下），因为简介通常很短。

### 长文卡片与合并转发

所有平台共用同一套规则，上限在「发送设置 → 卡片正文字数上限」（默认 2000 字，设为 0 不限制）：

- 正文没超过上限：卡片已含全文，只补发原图，不再重复文字
- 正文超过上限：卡片只作预览（前 2000 字 + 前段缩略图），完整正文按 1200 字分段，
  与全部图片按原文顺序交替合并转发
- 统计范围是「标题 + 正文」合并后的文案，所以抖音、快手、视频号这类把文案放标题的平台同样生效
- 微博文章、B 站图文动态把配文挂在每张图片上，会先按原文顺序摊平再统计，超限时文字与图片仍按原顺序交替转发
- 分段长度固定 1200 字（QQ 单条消息正文上限），不可配置
- 小黑盒、Pixiv 可用各自的「卡片正文字数上限」单独覆盖全局值；知乎已改为跟随全局
- 测试页的卡片模式遵循同一规则，文章按纵向流展示，不再使用九宫格

### 缓存清理

插件下载的媒体放在 AstrBot 的临时目录（`data/temp`），由 AstrBot 自带的
`TempDirCleaner` 统一回收，插件不单独维护清理任务：

- 每 10 分钟检查一次
- 总量超过 `temp_dir_max_size`（默认 1024 MB）时，按最旧优先删除，释放约 30%
- 想调整上限：改 AstrBot 主配置 `cmd_config.json` 的 `temp_dir_max_size`（单位 MB）

## 🧪 测试

仓库自带离线测试，不联网、不需要真实账号：

```bash
PYTHONPATH=. python -m pytest tests -q
```

覆盖链接路由、解析结果模型、卡片与发送策略、音质选择状态机和各平台解析器的回归用例。

## 🎉 致谢

本项目初始版本改自 [nonebot-plugin-parser](https://github.com/fllesser/nonebot-plugin-parser) 插件，如果想支持 parser 生态，可以给原仓库点个Star!


