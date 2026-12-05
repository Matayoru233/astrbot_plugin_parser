
<div align="center">

![:name](https://count.getloli.com/@astrbot_plugin_parser?name=astrbot_plugin_parser&theme=minecraft&padding=6&offset=0&align=top&scale=1&pixelated=1&darkmode=auto)

# astrbot_plugin_parser

_✨ 链接解析器 ✨_  

[![License](https://img.shields.io/badge/License-AGPL--3.0-blue.svg)](https://www.gnu.org/licenses/agpl-3.0.html)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-blue.svg)](https://www.python.org/)
[![AstrBot](https://img.shields.io/badge/AstrBot-3.4%2B-orange.svg)](https://github.com/Soulter/AstrBot)
[![上游作者](https://img.shields.io/badge/%E4%B8%8A%E6%B8%B8%E4%BD%9C%E8%80%85-Zhalstar-blue)](https://github.com/Zhalstar)
[![本分支](https://img.shields.io/badge/%E6%9C%AC%E5%88%86%E6%94%AF-Matayoru233-lightgrey)](https://github.com/Matayoru233)

</div>

## 📖 介绍

内置解析器适配矩阵（`—` 表示当前内置实现已禁用）：

| 平台 | 触发的消息形态 | 视频 | 图集 | 音频 | 备注 |
| --- | --- | :---: | :---: | :---: | --- |
| B 站 | `av` / `BV` / `bmBV`、视频/动态/直播/收藏夹/专栏/Opus 链接、短链 | ✅ | ✅ | ✅ | `bmBV` 提取音频；多 P 视频可指定分 P；下载失败时自动切换备用节点 |
| 抖音 | 分享短链、电脑端链接、`aweme_id`、作品 ID | ✅ | ✅ | ❌ | 支持视频与图文作品，部分内容需要 Cookie |
| 快手 | 标准链接、`v.kuaishou.com` 短链、`chenzhongtech.com` 链接 | ✅ | ✅ | ❌ | 支持视频与图集，登录态可提高解析成功率 |
| QQ 空间 | `h5.qzone.qq.com/ugc/share`、`mobile.qzone.qq.com/l` 公开分享链接/卡片 | ✅ | ✅ | ❌ | 默认关闭；可选 SnowLuma 自动凭证或手动 Cookie，保留公开页面回退 |
| 微信视频号 | `weixin.qq.com/sph` 短链、带 `token`/`eid` 的预览长链 | ✅ | ❌ | ❌ | 短链需要腾讯元宝 Cookie；预览长链自带凭证时可直接解析 |
| 微博 | 博文、视频、`show`、文章及分享链接 | ✅ | ✅ | ❌ | Cookie 可提升受限内容和登录态页面的可用性 |
| 小红书 | 标准链接、`xhslink.com` / `xhslink.cn` 短链、卡片 | ✅ | ✅ | ❌ | 支持视频笔记与图文笔记；标签去掉 `[话题]` 装饰后高亮；建议配置 Cookie |
| 小黑盒 | 社区帖子、分享链接、游戏详情链接/卡片 | ✅ | ✅ | ❌ | 支持图文混排与实况照片（静图 + 短视频）；可配置正文、原图和视频发送方式 |
| 知乎 | 专栏、问题、回答、想法链接/卡片 | ✅ | ✅ | ❌ | 解析正文中的图片和视频，登录态可改善受限页面访问；长文可按字数上限截断卡片、全文走合并转发（见「知乎长文截断」） |
| TikTok | 标准链接、`vt.tiktok.com` / `vm.tiktok.com` 短链 | ✅ | ✅ | ❌ | 照片集使用图文接口解析，失败时会在视频与图文路径间回退 |
| YouTube | 视频、Shorts、`youtu.be` 短链；`ym` + 链接 | ✅ | ❌ | ✅ | 普通链接下载视频；`ym` 前缀提取音频，通常需要 Cookie |
| Instagram | `p` / `reel` / `reels` / `tv` / `share` 链接 | ✅ | ✅ | ❌ | 支持帖子、图集和 Reels；Cookie 可提高私有或受限内容成功率 |
| Twitter / X | `twitter.com` / `x.com` 状态链接 | ✅ | ✅ | ❌ | 通过 fxtwitter 等源提取视频、图片和引用内容；含外文的推文（含中英混杂）自动调用已配置的大模型翻译并解释外文词（会消耗 Token，可在配置中关闭） |
| AcFun | `ac` 号、稿件链接、`communityCircle/moment` 动态 | ✅ | ✅ | ❌ | 视频以 3 路并发下载并合并 HLS 流；动态支持图文；Cookie 为可选项 |
| 网易云音乐 | 歌曲链接、`/mv`、`/event`、`163cn.tv` 短链、`fn.music.163.com` 分享页 | ✅ | ✅ | ✅ | 支持歌曲、MV、Mlog、笔记；音频以文件形式发送；音质可选标准 / 较高 / 高品质 / 无损；部分资源受版权或登录态限制 |
| QQ 音乐 | `c6.y.qq.com` 分享短链、`songDetail` / `playsong` 歌曲页、`mv` MV 页 | ✅ | ❌ | ✅ | 歌曲与 MV；音质可选标准 / 高品质 / 无损 / 母带（单曲 140MB+）；会员曲与无损音质需填入已开通绿钻的 Cookie |
| NGA | `ngabbs.com` / `nga.178.com` / `bbs.nga.cn` 主题链接 | ❌ | ✅ | ❌ | 返回主题首帖文本与图片；登录可见内容需要 Cookie |
| CPP 无差别同人站 | `icp.red` 短链、展品 `/d/`、图文 `/w/` 链接 | ❌ | ✅ | ❌ | 未登录时展品试阅会退化为仅封面；正文显示长度可配置 |

本插件目标：凡是链接皆可解析！尽请期待更新（如果可以,请提交PR）

> **本分支说明**
>
> 这是基于上游最新提交（v1.6.2）的个人修改版，已同步上游全部 PR。
> 相对上游补充了：QQ 音乐歌曲与 MV、网易云 MV / Mlog / 笔记、AcFun 动态、推特 fxtwitter 数据源与翻译、知乎文章及专栏解析方式；
> 并为 13 个平台补上卡片输出（上游原有 3 个：B 站、QQ 空间、知乎）。
>
> 已实测可用的卡片平台共 16 个：小黑盒、B 站、CPP、QQ 空间、AcFun、抖音、快手、网易云、NGA、TikTok、推特、微博、小红书、微信视频号、知乎、QQ 音乐（MV，需开启「单条重媒体仍渲染卡片」）。
>
> 暂未验证或已知不输出卡片：Instagram、YouTube。
>
> **这几个平台为什么没验证**：作者的账号 cookies 已被平台风控，无法跑通完整解析链路。
> 这类平台风控普遍较严，**Instagram 更是会直接踢出登录态并要求修改密码**。
> 因此强烈建议：**不要用主力账号的 cookies 做测试**，请使用小号或临时账号。
>
> - 上游仓库：[Zhalstar/astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)
> - 本分支：[astrbot_plugin_parser-dev](https://github.com/Matayoru233/astrbot_plugin_parser/tree/astrbot_plugin_parser-dev)
>
> 分支内的版本号标记为 v1.6.24，仅用于区分个人改动，不代表上游发行版本。

---

## 🎨 效果图

插件默认启用 PIL 实现的通用媒体卡片渲染。大部分平台统一为「卡片 + 媒体」两段输出：
卡片承载作者、时间、平台 logo、标题、正文与封面，媒体（图片或视频）随后单独发送。
（Instagram、YouTube 暂未接入卡片，见下方说明。）

<div align="center">

<img src="docs/images/xhs-card.jpg" width="170" />
<img src="docs/images/xiaoheihe-card.jpg" width="170" />
<img src="docs/images/bilibili-card.jpg" width="170" />
<img src="docs/images/acfun-moment-card.jpg" width="170" />
<img width="856" height="934" alt="f8dec87faaa0a6c646a49ae2e1d833b6_720" src="https://github.com/user-attachments/assets/03868e54-084f-41a2-a8df-93db65da26f8" />
<img width="856" height="533" alt="c0630943525398edc7136f33f1761be5" src="https://github.com/user-attachments/assets/d4f95b5e-0346-4cf4-8183-cadb7b90c84c" />

<sub>小红书 · 小黑盒 · B 站 · AcFun 动态 · 推特(X)</sub>

</div>

---

## 💿 安装

**方式一：插件市场（上游原版）**

在 AstrBot 插件市场搜索 `astrbot_plugin_parser` 安装，得到的是上游版本，**不含本分支的改动**。

**方式二：本分支（GitHub）**

```bash
cd AstrBot/data/plugins
git clone -b astrbot_plugin_parser-dev \
    https://github.com/Matayoru233/astrbot_plugin_parser.git
```

也可以下载 zip 解压到 `data/plugins/` 下，目录名保持 `astrbot_plugin_parser`。

安装完成后在 AstrBot 的插件管理里启用，配置项与上游一致。

## ⚙️ 配置

请在 AstrBot 的插件配置面板查看并修改。

### Cookie 获取

各平台在「平台配置 → 对应站点 → cookies」中填写，格式为 `key=value; key2=value2`（不需要 `Cookie:` 前缀）。

| 平台 | 是否必需 | 说明 | 获取方式 |
|---|---|---|---|
| B 站 | 视内容而定 | 公开视频不需要；大会员画质（1080P+ / 4K / HDR）与登录可见内容需要 | 登录 bilibili.com → F12 → Application → Cookies → 复制 `SESSDATA` |
| 抖音 | 提升成功率 | 公开作品多数可直接解析，风控或私密内容需要登录态 | 登录 douyin.com → F12 → Application → Cookies → 复制整串 |
| 快手 | 提升成功率 | 部分作品未登录会返回空结果 | 登录 kuaishou.com → F12 → Application → Cookies → 复制整串 |
| 小红书 | 建议配置 | 未登录常被要求登录，笔记详情可能缺失 | 登录 xiaohongshu.com → F12 → Application → Cookies → 复制 `web_session` |
| 微博 | 视内容而定 | 受限内容与登录态页面需要 | 登录 weibo.com → F12 → Application → Cookies → 复制 `SUB` |
| 知乎 | 视内容而定 | 公开内容不需；登录可见内容、风控拦截时需要 | 登录 zhihu.com → F12 → Application → Cookies → 复制 `z_c0` |
| 小黑盒 | 可选 | 部分帖子需要登录态才能看到完整内容 | 登录 xiaoheihe.cn → F12 → Network → 复制请求头里的 Cookie 整行 |
| NGA | 视内容而定 | 登录可见版面需要 | 登录 bbs.nga.cn → F12 → Network → 复制请求头里的 Cookie 整行 |
| CPP 无差别同人站 | 部分需要 | 公开展品可直接看，完整内容需登录 | 登录 allcpp.cn → F12 → Network → 复制 Request Headers 里的 `Cookie` 整行 |
| TikTok | 提升成功率 | 部分地区与内容需要登录态 | 登录 tiktok.com → F12 → Application → Cookies → 复制 `sessionid` |
| YouTube | 强烈建议 | 会员视频、年龄限制、地区限制需要 | 登录 youtube.com → 用 EditThisCookie 等插件导出，或 F12 复制整串 |
| Instagram | 强烈建议 | 不配只能解析极少数公开内容 | 登录 instagram.com → F12 → Application → Cookies → 复制 `sessionid`（通常还需 `csrftoken`、`ds_user_id`） |
| Twitter / X | 一般不需要 | 走 fxtwitter 等公开源；仅下载服务 `xdown.app` 会用到 | 需要时登录 xdown.app 复制整串 |
| AcFun | 可选 | 未登录多数内容可看，登录态更稳定 | 登录 acfun.cn → F12 → Application → Cookies → 复制整串 |
| 网易云音乐 | 视内容而定 | 免费曲不需要；VIP / 版权曲与高音质需要 | 登录 music.163.com → F12 → Application → Cookies → 复制 `MUSIC_U` 与 `__csrf` |
| QQ 音乐 | 视内容而定 | 免费曲不需要；会员曲与无损音质需要绿钻账号，`uin=o0811988956` 这种写法也认 | 登录 y.qq.com → F12 → Application → Cookies → 复制整串（须包含 `uin` 与 `qm_keyst`） |
| QQ 空间 | 必需（默认关闭） | 需要 QQ 登录态 | 推荐用 SnowLuma 自动凭证（扫码登录）；手动则在登录 h5.qzone.qq.com 后复制 `uin`、`skey`、`p_skey` |
| 微信视频号 | 短链必需 | 短链必须带元宝 Cookie；预览长链自带凭证时不需要 | 登录 yuanbao.tencent.com → F12 → Application → Cookies → 复制整串 |
| Metube | 不需要 | 视频下载交给外部 Metube 服务，插件侧不保存 Cookie | — |

> ⚠️ **Instagram / YouTube  Cookie 风险**
> 这两个平台风控较严，使用主账号 Cookie 可能触发异常登录检测。
> Instagram 已知会**直接踢出登录态并强制要求修改密码**。
> 建议使用**小号或临时账号**的 Cookie，不要拿日常使用的主力账号测试。

**通用获取方法**

1. 浏览器登录目标站点
2. 按 `F12` 打开开发者工具
3. 切到 `Network`（网络）标签，刷新页面
4. 点任意一个请求，在 `Request Headers` 里找到 `Cookie:`
5. 复制这一行的值（去掉 `Cookie: ` 前缀）

**注意**：Cookie 有有效期，通常几周到几个月。失效后表现为「解析失败」「需要登录」，此时重新获取即可。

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
| 音质选择等待秒数 | 通用设置 | 30 | 可调 10–120 秒 |

> ⚠️ 母带单曲 140MB 以上，下载与上传都慢。「资源最大大小」默认 90MB，要用母带需先调高该值。

### 知乎长文截断

知乎解析器新增配置项 `card_text_limit`（插件配置 → 解析器 → 知乎解析器）：

- `2000`（默认）：专栏文章 / 回答的正文超过 2000 字时，卡片只显示前 2000 字（尽量截在句末），末尾提示「正文共 X 字，完整内容见下方合并转发」。
- 完整正文按段落分片（每片不超过 1200 字，避免超出 QQ 单条消息长度限制），并与图片、视频按原文顺序混排进一条合并转发消息。
- 正文没有超过上限时行为完全不变，不会额外发送文字消息。
- 想恢复「正文完整进卡片」的旧行为，把该项设为 `0` 即可。

建议值 `800 ~ 2000`。上限设得过大（例如 5000 以上）时卡片依然会很长，截断的意义就不大了。

## 🎉 指令

|   指令   |         权限          |        说明        |
| :------: | :-------------------: |  :---------------: |
| 开启解析 |      ADMIN            |     开启当前会话的解析功能      |
| 关闭解析 |      ADMIN            |    关闭当前会话的解析功能      |
|  blogin  |      ADMIN           |   扫码获取 B 站凭证 |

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
   - 在非简洁模式或无直传媒体时生成媒体卡片  
   - 使用 PIL 渲染并缓存图片

9. **消息合并与发送**  
    - 当消息段数量超过阈值时自动合并为转发消息  
    - 最终将结果发送到对应会话

---

## 🧩 扩展

插件支持自定义解析器，通过继承 `BaseParser` 类并实现 `platform`, `handle` 即可。

示例解析器请看 [示例解析器](https://github.com/Zhalslar/astrbot_plugin_parser/blob/main/core/parsers/example.py)

---

## 🧪 测试

`tests/` 下是可本地运行的单元测试（unittest，不联网、不调用真实解析接口，只用 mock 构造数据）。

```bash
# 在插件目录（与 main.py 同级）执行，一次跑完
PYTHONPATH=. python -m unittest discover -s tests -t .

# 只跑某个模块
PYTHONPATH=. python -m unittest tests.test_routing
```

| 测试文件 | 覆盖内容 |
|---|---|
| `test_routing.py` | 各平台典型链接能否被分到对应解析器、关键词优先级 |
| `test_data_model.py` | 空结果判定（是否该报「未解析到内容」）、资源指纹稳定性、卡片取链时图片不抢占 |
| `test_render_resources.py` | 卡片资源缺失时是否优雅降级、回退字体候选 |
| `test_regression.py` | 推文 ID 提取、文件名截断、翻译开关、配置字段对齐、失败提示脱敏、B 站重试与错误码、网易云音质档位 |
| `test_qqmusic.py` | QQ 音乐音质降级顺序（含母带）、按 `filename` 挑 vkey 直链、Cookie 中 uin 提取、MV 档位选择 |
| `test_quality_prompt.py` | 选音质的数字/关键词匹配、超时兜底、多人状态隔离 |
| `test_zhihu_card_limit.py` | 知乎卡片字数上限、正文分片、合并转发分组 |

> 运行前需已安装 AstrBot 及插件依赖（测试会 `import` 插件包）。

---

## 🎉 致谢

**原始项目**

本项目的初始版本改自 [nonebot-plugin-parser](https://github.com/fllesser/nonebot-plugin-parser)，请前往原仓库给作者点个 Star。

**上游项目**

[Zhalstar/astrbot_plugin_parser](https://github.com/Zhalstar/astrbot_plugin_parser)（作者 饰乐）是这个分支的直接来源。
卡片渲染框架、各平台解析器的基础实现、B 站直播与收藏夹支持等核心能力均出自该项目。

**本分支**

[Matayoru233](https://github.com/Matayoru233) 在上游基础上补充了网易云 MV/Mlog/笔记、AcFun 动态、
推特翻译，并让 12 个原本没有卡片的平台接入了卡片渲染，以及一些个人定制。

> 本分支的问题请提到 [本仓库 Issues](https://github.com/Matayoru233/astrbot_plugin_parser/issues)，
> 上游的讨论请走 [上游仓库](https://github.com/Zhalstar/astrbot_plugin_parser/issues)。

## 🤪 注意

- 本分支是个人维护的修改版，与上游功能存在差异。遇到问题请优先在
  [本仓库 Issues](https://github.com/Matayoru233/astrbot_plugin_parser/issues) 反馈，不要打扰上游作者。
- 想用纯官方版本，请前往 [上游仓库](https://github.com/Zhalstar/astrbot_plugin_parser)。
- AstrBot 插件开发交流群：460973561（上游作者的群，非本分支专属）。

