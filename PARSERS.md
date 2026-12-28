# 解析器索引

各节记录平台支持的内容、解析流程中的特殊行为和维护入口。功能矩阵见 [README.md](README.md)。链接样例统一维护在 [cases.toml](tests/parsers/cases.toml)，由 [test_cases.py](tests/parsers/test_cases.py) 覆盖。

抖音、快手、小红书、TikTok、Instagram、B 站、微博、QQ 空间、X、视频号、AcFun、豆瓣、CPP、Pixiv、老福特、TapTap 和米游社支持识别各自来源中的相册、轮播或独立附件批次。图集条目保留来源顺序，正文中的内嵌插图保留原位置。

B 站、微博、X 和知乎展开平台随主帖返回的转发和引用链，按顺序保留各帖的正文、媒体和嵌入作品。

新增解析器时，单独添加一个二级标题，写明支持范围、实现入口和相关测试。平台行为变化时，同步更新对应章节及受影响的用户说明。

## B站

视频、分 P、番剧、直播、动态、专栏、图文和稍后再看。裸 BV/AV 号可解析，裸 BV 默认选第 1 P。分 P 只从目标链接读取，避免误用同一消息另一条链接的参数。部分高清画质需登录。登录后可读取当前分 P 的 AI 总结。专栏保留正文与图片的原始顺序，收藏夹条目包含视频链接、简介与封面。支持视频搜索。

动态内嵌视频以 `relation="embed"` 的帖子引用保存在正文中。视频评论和播放量归入视频帖子，动态自身的评论总数取动态统计。视频的投币数和弹幕数保存在平台专有统计中。

WebUI 的视频、动态和图文评论优先按 B 站返回的偏移量续页。只有首批明确提示还有下一页却未提供偏移量时，才尝试 B 站的页码接口。接口表示结束时停止续页。作品评论统计多于实际返回内容时，WebUI 提示仅提供首批评论。重复评论只显示一次，平台要求登录时会显示提示。

评论接口确认 UP 主回复过一级评论时，聊天和 WebUI 显示「作者回复过」。

实现见 [bilibili/](core/parsers/bilibili/)。测试见 [解析](tests/parsers/bilibili/test_parser.py)、[登录](tests/parsers/bilibili/test_login.py)、[搜索](tests/parsers/bilibili/test_search.py)。

## 抖音

视频、普通笔记、图集和直播间。直播间预览显示开播状态，以及平台提供的观看人数和封面。视频探测失败时可回退到页面播放地址。图集保留静图和实况照片的原始顺序及平台提供的共享配乐。聊天发送时可把实况片段和配乐合为视频。静图按原顺序发送，配乐随解析结果保留。WebUI 按原顺序预览静图和实况片段。搜索需要抖音登录态。评论正文的普通表情从公开目录读取，`[图片表情]` 使用对应评论返回的贴纸地址，在原位置独立成行。WebUI 支持点击放大和播放动图，表情不可用时保留原标记。

公开详情接口与分享页可能把未披露的播放量返回为 `0`。播放量优先使用已取得的正数，只有零值或缺失时视为未知。点赞、收藏和分享量保留接口原值。

视频时长将来源的毫秒转换为秒。分享页缺少时长时，使用作品详情返回的时长。

WebUI 按抖音返回的游标续载一级评论。聊天和 WebUI 显示「作者赞过」「作者回复过」，并保留一级评论接口附带的楼中楼。

实现见 [douyin/](core/parsers/douyin/)。测试见 [解析](tests/parsers/douyin/test_parser.py)、[直播](tests/parsers/douyin/test_live.py)、[登录](tests/parsers/douyin/test_login.py)、[搜索](tests/parsers/douyin/test_search.py)。

## 快手

视频、图文和实况照片。覆盖移动分享域名、Gifshow 链接及实况照片图集，图集保留原始顺序和平台提供的可用配乐来源。搜索需要快手网页版 Cookie。评论和楼中楼的表情通过免登录表情目录解析，找不到贴纸或图片加载失败时显示原标记。

实现见 [kuaishou/](core/parsers/kuaishou/)。测试见 [解析](tests/parsers/kuaishou/test_parser.py)、[搜索](tests/parsers/kuaishou/test_search.py)。

## 小红书

视频笔记、图文笔记和实况照片。覆盖分享短链及 `.cn` 短链，登录通过扫码流程接入。

正文和视频简介使用 `tagList` 还原已知话题。有话题链接或可识别的话题 ID 时生成链接，只有名称时显示 `#话题名`。

笔记的点赞、收藏和分享量支持带千位分隔符的整数以及 `K`、`M`、`B`、`万`、`亿` 缩写。缩写按平台显示值换算为整数，原始字符串按 `Post` 字段名存入 `Post.approximate_counts`。`999+` 等下限计数只保留原始字符串，供信息卡和 WebUI 按平台原样展示。

实现见 [xiaohongshu/](core/parsers/xiaohongshu/)。测试见 [解析](tests/parsers/xiaohongshu/test_parser.py)、[登录](tests/parsers/xiaohongshu/test_login.py)。

## 小黑盒

社区帖子与游戏页，帖子 HTML 正文转成 Markdown，并按原文顺序混排图片、实况照片和视频。游戏页保留解析到的各个不同视频。评论和回复中的内置表情按网页端图集映射恢复为行内贴图，未知表情和加载失败的贴图保留原文字标记。登录态由平台模块处理。

WebUI 按页码续载帖子评论，每页保留接口自带的楼中楼。

实现见 [xiaoheihe/](core/parsers/xiaoheihe/)。测试见 [解析](tests/parsers/xiaoheihe/test_parser.py)。

## 微博

微博、转发、长文、文章、视频和实况照片。游客会话可搜索首页，后续搜索页需要登录。微博状态和文章正文保留 HTTP(S) 链接，状态正文省略链接内的装饰图标。文章的 HTML 正文转成 Markdown，图片保留原位置和替代文本。评论和回复保留官方表情在原 HTML 中的位置，文章评论的纯文本表情标记通过公开表情目录解析。图片不可用时显示替代文字。评论会显示接口提供的属地和博主点赞，头像优先使用高清图。

实现见 [weibo/](core/parsers/weibo/)。测试见 [解析](tests/parsers/weibo/test_parser.py)、[登录](tests/parsers/weibo/test_login.py)、[搜索](tests/parsers/weibo/test_search.py)。

## 老福特

支持公开文字帖、图片帖、MP4 视频帖和 `s.lofter.com/-s/` 分享短链。正文转为 Markdown，保留原文链接和内嵌图片的位置，独立附件按接口顺序追加。视频保留平台提供的封面和时长。评论读取首批热门和普通评论，并保留响应自带的楼中楼和表情。

支持免登录按标签搜索公开帖子，例如 `老福特搜索 插画`。候选按平台顺序返回，分页按接口实际消费的批次游标推进并保留整批有效候选，封面按需加载，选中后读取原帖正文和媒体。

实现见 [lofter.py](core/parsers/lofter.py)。测试见 [解析](tests/parsers/test_lofter.py)。

## 知乎

问题、回答、专栏和想法。问题页保留完整问题详情和首条回答，想法保留响应附带的引用链。正文中的引用、列表和代码块按 Markdown 渲染。页面截断或访问失败时，部分内容会回退到 API。文章和评论可能需要登录，也容易触发风控。赞同和收藏通过帖子的结构化统计字段展示。

WebUI 按知乎返回的续页位置加载文章、回答和问题的一级评论。

实现见 [zhihu/](core/parsers/zhihu/)。测试见 [解析](tests/parsers/zhihu/test_parser.py)、[登录](tests/parsers/zhihu/test_login.py)。

## QQ空间

公开说说正文、图片、视频和评论。图片与视频按来源顺序展示，外部链接随原正文保留。分享页、API 和媒体处理分模块实现。启用评论采集时，登录后的说说详情会按评论和回复 ID 合并分享页预览，只有候选唯一时才用正文匹配，补齐缺失的计数和时间。配置中的 Cookie 更新后会清理平台缓存，OneBot 自动登录态在重新解析时读取。评论总数优先使用详情响应给出的总数，其次使用分享页的总数。评论和楼中楼中的站内表情从腾讯 CDN 免登录加载，图片不可用时保留原标记。

浏览量取自公开分享页。具备登录态时，从说说详情读取平台展示的发布设备或客户端，并显示在浏览量右侧。评论保留来源提供的 ID、置顶状态和发布设备或客户端。楼中楼保留已知的回复对象昵称，正文中的用户提及显示为「@昵称」。

实现见 [qzone/](core/parsers/qzone/)。测试见 [解析](tests/parsers/qzone/test_parser.py)、[API](tests/parsers/qzone/test_api.py)。

## 视频号

视频和图片帖。分享短链先获取预览参数再读作品数据。短链访问需要腾讯元宝登录态，扫码登录流程由该平台模块提供。

点赞和转发量作为帖子互动统计展示。预览接口返回 `1.2万` 等缩写时，保留原文供统计区展示。

实现见 [shipinhao/](core/parsers/shipinhao/)。测试见 [解析](tests/parsers/shipinhao/test_parser.py)、[登录](tests/parsers/shipinhao/test_login.py)。

## 公众号

公众号文章、图片帖和含视频的帖子。文章封面排在正文前，已出现在正文中的封面原样保留。文章正文用 Markdown 保留引用、代码块和表格，图片和视频按原文顺序保留。视频加载时按清晰度、时长和大小配置选择可用版本，超限时预览仍保留视频条目。验证跳转会报告访问验证要求。

图片帖提取配文中的可见文字和换行，原图按相册顺序随信息卡发送。文章和图片帖会采集页面提供的公众号头像。

实现见 [wechat_article.py](core/parsers/wechat_article.py)。测试见 [解析](tests/parsers/test_wechat_article.py)。

## 腾讯频道

频道公开帖子和分享卡片，帖子内容可包含多段视频和音频。作者头像随公开帖子详情加载。

使用游客会话读取公开帖的首批一级评论、评论总数和同批返回的楼中楼回复。一级评论按全局「评论请求数量」请求，设为 `0` 时跳过评论请求。评论接口不可用时仍可解析帖子。

评论和回复中的 QQ 系统表情按编号从腾讯 CDN 加载，在 WebUI 中行内显示。图片不可用时显示 `[表情]`。

支持免登录按关键词搜索全站公开帖子。聊天可使用 `腾讯频道搜索 <关键词>`，WebUI 可选择腾讯频道搜索。选中候选后通过公开帖子链接解析，封面按需加载。

实现见 [qqchannel/](core/parsers/qqchannel/)。测试见 [解析、搜索与卡片路由](tests/parsers/qqchannel/test_parser.py)。

## 微视

微视分享短链和分享页中的视频。

通过分享页的评论接口免登录读取首批一级评论、评论总数和评论者头像。启用评论请求后保留接口返回的整批评论，接口不可用时仍可解析视频。

实现见 [weishi.py](core/parsers/weishi.py)。测试见 [解析](tests/parsers/test_weishi.py)。

## 贴吧

主题首帖、图片和视频。首帖 HTML 转成 Markdown，保留各张图片、各段视频与正文的相对顺序。连续两张及以上的贴吧上传图片在原位置组成图集，支持逐张下载，单张插图仍保留在正文原位置。帖子详情读取楼主头像、用户 ID、公开主页、发布时间、客户端和首楼点赞量，所属吧的名称和 ID 分别记录在 `Post.extra` 的 `forum_name` 和 `forum_id`。登录相关逻辑独立放在 `login.py`。

启用评论采集时，读取未筛选的回复总数和首页楼层，支持按原页码继续加载。回复总数沿用贴吧页面的口径，包含楼中楼。每条楼层回复保留头像、帖子 ID、发布时间、客户端和楼中楼数量。只看楼主时返回筛选后的回复楼层，评论总数留空。

支持免登录搜索公开帖子。使用 `贴吧搜索 <关键词>` 或在插件 WebUI 选择贴吧，按「搜索请求数量」向接口请求候选并保留返回的整批结果。候选提供标题、摘要、作者、封面、时长、播放量和互动数，选中后按帖子链接解析；解析沿用现有的登录要求。

实现见 [tieba/](core/parsers/tieba/)。测试见 [解析](tests/parsers/tieba/test_parser.py)、[登录](tests/parsers/tieba/test_login.py)、[搜索](tests/parsers/tieba/test_search.py)。

## 番茄小说

公开作品页展示简介、封面、作者头像、分类、完结状态、字数和章节数，并附首章与最新章链接。公开章节页展示章节标题、所属作品、作者、字数及发布日期。

可在「平台管理」手填番茄小说网页版 Cookie。作品和章节预览通过公开页面获取。

实现见 [fanqie/](core/parsers/fanqie/)。测试见 [解析](tests/parsers/fanqie/test_parser.py)。

## 红果

免登录识别 `novelquickapp.com/s/` 分享短链、`video-animation-share` 与 `video-detail-share` 分享页，以及 `hongguoduanju.com/detail?series_id=…` 和 `/player/系列ID/分集ID`。详情链接和未指定分集的分享页默认第一集。App 分享的 `vid` 无法匹配官网列表时，解析官网第一集。

从官网详情页读取剧名、简介、封面、演员、发布时间、总集数和公开分集列表，展示指定集的序号及总集数，并附官网播放链接。分集链接沿用官网给出的数字或 `v1_` 分集 ID。指定分集在官网的游客可看范围内，且该集播放页确认允许免登录播放时，读取官网游客播放器返回的视频。取流失败时继续展示剧集资料和播放链接。

信息卡展示红果 Logo 和当前分集的官网播放链接。官网提供演职员资料时，卡片显示首位演员的昵称和头像，其他演员列在正文中。

解析结果保留剧集标签、备案号、全剧评分与热度。播放页提供分集简介、海报、画幅、点赞和评论时，按指定集采集。收藏数沿用官网的全剧口径。评论保留页面内嵌的首批结果，通过官网表情图还原 `[鼓掌]` 等标记。整剧短评单独存放，热度与播放量分别处理。

可在「平台管理」手填并保存红果网页版 Cookie。剧集解析目前使用官网公开页面。

平台默认开启（fork 需求），可在「平台管理」关闭。已有配置若缺少条目，可在插件设置的「解析器」列表中添加。

实现见 [hongguo.py](core/parsers/hongguo.py)。测试见 [解析](tests/parsers/test_hongguo.py)。

## 今日头条

公开文章、分享短链和视频。富文本正文转成 Markdown，只有纯文本的微头条按原文展示。视频解析从页面数据中读取播放地址。

通过网页 `/article/v2/tab_comments/` 接口免登录获取公开文章、微头条和视频的首批一级评论及评论者头像。按「评论请求数量」请求一级评论，接口不可用时继续展示正文和媒体。

WebUI 通过头条移动网页的公开表情目录将 `[捂脸]` 等评论标记还原为行内图片。未识别或加载失败时显示原标记。

WebUI 按接口返回的原始条目推进偏移量，接口明示结束或返回空页时停止。

支持免登录搜索公开图文文章。使用 `今日头条搜索 <关键词>` 或在插件 WebUI 选择今日头条，按页请求移动搜索页的图文结果并保留返回的整批条目，每页最多 10 条。候选提供标题、摘要、作者、封面、发布时间、阅读量和互动数，选中后按文章链接解析。

实现见 [toutiao.py](core/parsers/toutiao.py)。测试见 [解析](tests/parsers/test_toutiao.py)、[搜索](tests/parsers/test_toutiao_search.py)。

## 豆瓣

支持电影和图书条目、公开小组帖。小组帖正文转成 Markdown，内嵌图片保留原位置，横排相册补在正文后。

搜索分别请求电影和图书的免登录 `subject_suggest` 接口，两类候选交替排列。接口返回的建议一次展示。一个接口失败时仍可返回另一类候选，选中后复用条目解析。

小组帖的 WebUI 评论按普通评论的偏移量续载。热门评论随首批展示。

实现见 [douban.py](core/parsers/douban.py)。测试见 [解析与搜索](tests/parsers/test_douban.py)。

## Acfun

视频稿件和社区动态，支持关键词搜索。稿件页可提供视频播放列表，动态重复图片只保留一份。启用评论预览后，通过网页接口免登录读取首批一级评论、评论总数和评论者头像，请求失败时仍可解析正文。评论者头像优先读取 `headUrl`，其次尝试 `userHeadImgInfo` 中的缩略图。接口返回 `deviceModel` 时，评论预览会显示设备型号。评论中的 AcFun 表情使用免登录表情包目录解析，找不到图片或图片加载失败时显示原标记。

WebUI 按页码续载视频和动态的一级评论。

实现见 [acfun.py](core/parsers/acfun.py)。测试见 [解析](tests/parsers/test_acfun.py)。

## CPP

展品和作品页，支持 `icp.red` 短链。图文作品转为 Markdown 并保留内嵌图片的位置。试阅接口拒绝访问时回退到展品封面，未登录时仅返回公开可用内容。

支持免登录搜索公开展品和后花园图文，两类接口分别按搜索请求数量的一半向上取整请求，候选交替展示。公开图文按「评论请求数量」请求一级评论。开启「补取楼中楼」时，预览回复不足的楼层会额外请求最多五条回复。解析器保留实际返回的评论和回复。

实现见 [allcpp.py](core/parsers/allcpp.py)。测试见 [解析与搜索](tests/parsers/test_allcpp.py)。

## Pixiv

插画、漫画、小说和标签搜索。插画和漫画的原图按页收录为图集，单页作品也走图集附件逻辑，聊天发送时保留原图。小说正文保留接口返回的原文及分页、注音、跳转等标记。R18 内容受插件限制。

启用「补取楼中楼」时，在首批一级评论的请求数量范围内，为有回复的评论另取首批楼中楼。

WebUI 按接口返回的续页标记加载插画、漫画和小说的一级评论。

实现见 [pixiv.py](core/parsers/pixiv.py)。测试见 [解析与搜索](tests/parsers/test_pixiv.py)。

## NGA

公开主题支持免登录预览首帖、图片和回帖。启用评论请求后，按链接的 `page` 参数读取整页回帖，省略时读取第 1 页，并保留同批返回的楼中楼。回帖接口不可用时仍展示首帖。回帖和楼中楼按需加载公开头像，匿名或无可用头像时展示占位。

使用 `NGA搜索 魔兽` 或在 WebUI 选择 NGA 搜索。默认检查艾泽拉斯议事厅（`fid=7`）前 3 页的帖子标题。用 `NGA搜索 fid:<版块ID> <关键词>` 切换版块，WebUI 的搜索框也支持 `fid:<版块ID> <关键词>`。

WebUI 从链接指向的回帖页继续向后加载。

实现见 [nga.py](core/parsers/nga.py)。测试见 [解析](tests/parsers/test_nga.py)。

## TapTap

动态图文、评论和探索区视频。动态的标题块、列表项和分隔线用 Markdown 表达。内嵌图片按正文顺序保留，附件补入正文中未出现的图片。接口单独提供的置顶视频可解析为 HLS。评论和回复中的站内表情随文字行内显示，图片不可用时显示表情文字，正文和附件重复返回的评论配图只展示一次。

支持免登录搜索社区动态和视频帖。搜索候选沿用 TapTap 返回的顺序，选中后预览动态正文、媒体和评论。封面按需加载。

评论和回复中以普通文字返回的 `[表情_…]` 标记使用 TapTap 网页端内置表情映射，未知标记保留原文。

实现见 [taptap.py](core/parsers/taptap.py)。测试见 [解析与搜索](tests/parsers/test_taptap.py)。

## 酷安

支持酷安官网、移动分享域名和酷安 1s 的 `/feed/<ID>` 动态链接。从酷安 1s 读取公开正文、配图和作者，结果链接指向酷安原帖。评论请求读取首屏，保留其中的楼中楼。采集数量设为 `0` 时跳过评论页，评论页不可访问时仍返回主帖。

评论和楼中楼中的内置表情按分享页提供的官方图片地址还原。识别或加载失败时保留原文字。楼中楼包含明确标记为原帖作者的回复时，聊天和 WebUI 在一级评论显示「作者回复过」。作者回复没有独立头像时，复用原帖头像。
酷安 1s 只提供被回复用户的信息。被回复的用户名与本楼作者一致时，聊天和 WebUI 省略重复的回复对象。

酷安默认关闭。已有配置可在插件设置的「解析器」列表中添加并启用。

实现见 [coolapk.py](core/parsers/coolapk.py)。测试见 [解析](tests/parsers/test_coolapk.py)。

## 米游社

公开图文帖、视频帖、移动分享页及原神千星奇域关卡。图文帖的 HTML 正文转成 Markdown，图片保留原位置，省略图片遮罩上的“超链图片”提示。评论和楼中楼的文字表情通过米游社公开表情目录还原为行内图片，识别或加载失败时显示原文。

通过网页 `/post/wapi/searchPosts` 接口免登录搜索各分区的公开帖子，按平台顺序展示结果。使用 `米游社搜索 <关键词>` 或在插件 WebUI 选择米游社，选中候选后即可预览帖子。

WebUI 使用接口返回的续页位置加载评论，并保留同批返回的楼中楼。

实现见 [miyoushe.py](core/parsers/miyoushe.py)。测试见 [解析与搜索](tests/parsers/test_miyoushe.py)。

## 虎扑

支持桌面、移动端和分享链接，从页面数据读取主帖和发帖作者头像。主帖 HTML 转成 Markdown。聊天发送遵循插件的「渲染信息卡」设置，头像不可用时卡片显示占位图。启用评论请求后，通过移动端接口按配置请求首批回帖，并保留实际返回的评论和回复。

通过移动网页的 `/api/v2/search2` 接口免登录搜索公开帖子。使用 `虎扑搜索 <关键词>` 或在插件 WebUI 选择虎扑，选中候选后可预览主帖。

WebUI 按移动端接口的评分顺序继续加载回帖。

实现见 [hupu.py](core/parsers/hupu.py)。测试见 [主帖解析与搜索](tests/parsers/test_hupu.py)。

## CSDN

支持免登录搜索公开博客文章，候选按 CSDN 的顺序展示。聊天可用 `CSDN搜索 <关键词>`，WebUI 可选择 CSDN 后搜索。

适配矩阵中的视频项按 CSDN 学院下线后的内容范围标注。直播和回放归入直播内容。

公开博客文章。正文保留 HTTP(S) 链接。代码块保留网页标注的语言、缩进和换行，按正文中的原始顺序显示。

带单行表头的普通表格按正文顺序展示。WebUI 支持横向滚动。长文达到阈值时发送 Markdown 文件。

通过网页评论接口免登录获取首批公开一级评论、评论总数和评论者头像。按「评论请求数量」请求一级评论，接口不可用时仍展示正文。

WebUI 按页码续载公开一级评论。

实现见 [csdn.py](core/parsers/csdn.py)。测试见 [解析与搜索](tests/parsers/test_csdn.py) 和 [代码块与表格在线用例](tests/parsers/cases.toml)。

## 博客园

公开博客文章。正文保留标题层级、段落内的粗体和 HTTP(S) 链接。WebUI 和聊天信息卡保留代码的缩进和换行，并显示行内公式和独立公式的 LaTeX 源码。长文达到阈值时发送 Markdown 文件。

带单行表头的普通表格按正文顺序显示，WebUI 支持横向滚动。表格在信息卡中保持完整，超过单页时单独出图。

正文内嵌的 WebM 和 MP4 直链按原文顺序显示。支持博客园和 Gitee 的直链，下载时检查跳转目标并沿用插件的大小限制。

作者头像从公开文章列表的前三页按博客地址匹配。列表里有该作者的头像时，预览会显示头像。

实现见 [cnblogs.py](core/parsers/cnblogs.py)。测试见 [解析](tests/parsers/test_cnblogs.py)。

## Linux DO

Discourse 主题首帖和随主题返回的跟帖。首帖 HTML 转成 Markdown，保留引用、代码块、表格和 HTTP(S) 链接。部分内容会报告登录或验证要求。

实现见 [linuxdo.py](core/parsers/linuxdo.py)。测试见 [解析](tests/parsers/test_linuxdo.py)。

## GitHub

公开仓库搜索和仓库主页预览。候选只保留仓库标识、完整仓库名和链接。解析主页时读取 GitHub 生成的 Open Graph 预览图，智能发送直接发送这张图。

GitHub、Gitee 和 GitLab 仅匹配单独发送的链接，支持查询参数和锚点。

实现见 [github.py](core/parsers/github.py)。测试见 [仓库解析与搜索](tests/parsers/test_github.py)。

## Gitee

支持公开仓库及 Issue 预览。关键词搜索通过网页搜索接口查找仓库，遇到 HTTP 405 时重试同一查询。解析 Issue 时核对它所属的仓库，并直接使用 API 提供的 Markdown 正文。仓库星标数进入收藏量字段，仓库简介只显示来源提供的 Fork 数。

实现见 [gitee.py](core/parsers/gitee.py)。测试见 [解析与搜索](tests/parsers/test_gitee.py)。

## GitLab

通过免登录的 GitLab.com Projects API 搜索公开项目，结果按星标数降序排列。解析支持嵌套命名空间下的项目、公开 Issue 和 Work Item，并排除机密条目。Issue 正文直接使用 API 提供的 Markdown。项目星标数进入收藏量字段，项目简介只显示来源提供的 Fork 数。

实现见 [gitlab.py](core/parsers/gitlab.py)。测试见 [解析与搜索](tests/parsers/test_gitlab.py)。

## TikTok

视频和照片集。照片短链落地后使用图文接口，视频优先使用 H.264 来源。

实现见 [tiktok.py](core/parsers/tiktok.py)。测试见 [解析](tests/parsers/test_tiktok.py)。

## Instagram

视频、Reels 和轮播帖，轮播媒体保留原始顺序。Stories 需要 Cookie。

实现见 [instagram.py](core/parsers/instagram.py)。测试见 [解析](tests/parsers/test_instagram.py)。

## X

X/Twitter 文字、媒体和引用帖通过 FxTwitter 的线程接口免登录解析。正文使用 Markdown，保留原有格式，并在原位置为可见网址添加行内链接。引用帖保留原帖配图。接口只返回引用帖的不可用标记和 ID 时，在引用区显示原帖地址。启用评论请求后，从会话接口读取首批一级评论。评论只省略接口标为正文范围之外的开头回复提及，保留正文内的 @。主帖、引用帖和回复各自使用接口提供的原文语言标签。

实现见 [x.py](core/parsers/x.py)。测试见 [解析](tests/parsers/test_x.py)。

## YouTube

YouTube 视频链接由 yt-dlp 解析。结果保留视频、封面、时长及提取器提供的章节和字幕轨。字幕按需下载，视频下载时检查时长限制。部分视频需要 Cookie。

支持按关键词搜索视频，每页最多 20 条，无需登录；搜索只返回视频结果，不含 Shorts、频道和播放列表。候选提供标题、作者、封面、时长、播放量和摘要，选中后按视频链接解析。 播放量支持万、亿和 K/M/B 等缩写；合作视频保留作者显示名称，仅在该名称对应单一频道时附带频道链接。

实现见 [youtube.py](core/parsers/youtube.py)。测试见 [解析](tests/parsers/test_youtube.py) 和 [搜索](tests/parsers/test_youtube_search.py)。

## Metube

启用后接管 YouTube 解析入口并保留可用的视频元数据，包括章节与字幕轨。加载时先检查时长和预估大小，再通过独立 MeTube 服务提交任务、轮询并取回文件。超限仍返回视频条目。该解析器只支持链接解析。

实现见 [metube.py](core/parsers/metube.py)。测试见 [解析](tests/parsers/test_metube.py)。

## V2EX

默认使用插件配置的代理访问公开主题。通过 topics API 读取内容，将已渲染的 HTML 转成 Markdown，并保留 HTTP(S) 链接。响应缺少可用 HTML 时保留纯文本正文。

关键词搜索通过 SoV2EX 社区索引的公开搜索接口读取公开主题，免登录，每页最多 50 条。候选提供标题、作者、摘要（最多 200 字符）、发布时间和回复数，选中后按主题链接解析；搜索不额外请求主题正文。

实现见 [v2ex.py](core/parsers/v2ex.py)。测试见 [解析](tests/parsers/test_v2ex.py)、[搜索](tests/parsers/test_v2ex_search.py)。

## Steam

商店游戏搜索、商店页、截图、预告片和玩家评测。商店页按接口顺序保留所有有效截图和预告片，媒体按需下载。评论接口返回的推荐数和不推荐数连同评测查询范围一起保存在平台专有统计中。玩家评测的 `schinese` 和 `tchinese` 分别转换为 `zh-Hans` 和 `zh-Hant`，供翻译判断使用。评论接口受限时仍保留可访问的商店信息。

实现见 [steam.py](core/parsers/steam.py)。测试见 [解析与搜索](tests/parsers/test_steam.py)。

## Telegram

公开频道和帖子链接优先走免登录网页预览，提取正文、图片、相册和 10MB 以内视频。网页预览不可用、视频超过 10MB 或解析私密频道链接（`t.me/c/...`）时，若环境已安装 `telethon` 并配置 `api_id`、`api_hash` 与登录态（支持扫码登录保存 StringSession），自动切换到 MTProto 拉取媒体并对大文件分片并发下载；未登录时对公开超限视频保留封面和提示。

实现见 [telegram](core/parsers/telegram/)。测试见 [解析](tests/parsers/test_telegram.py)。

## 网易云音乐

单曲、笔记/动态、MV、Mlog 与直链音频。支持 `163cn.tv` 分享短链、`music.163.com` 的网页版/移动版单曲与 MV、Mlog 链接、`y.music.163.com/m/song` 以及 `music.126.net` 的 `.mp3` 直链和 `music.163.com/song/media/outer/url` 外链。默认开启交互式音质询问，关闭后使用配置的默认音质；目标音质不可用时按配置档位依次降级。跨插件 API、LLM 工具等非交互入口自动按默认音质重建完整结果。笔记与 Mlog 页面使用桌面 UA 读取内嵌数据；需要登录态的曲目通过平台 Cookie（`music.163.com`）提供。平台默认开启（fork 需求），可在「平台管理」中关闭。

实现见 [ncm.py](core/parsers/ncm.py)。测试见 [test_ncm.py](tests/test_ncm.py)、[test_quality_prompt.py](tests/test_quality_prompt.py)。

## QQ 音乐

单曲与 MV。支持 `c6.y.qq.com` 分享短链与 QQ 群音乐卡片、`i2.y.qq.com` / `i.y.qq.com` 移动分享页（`songmid`、`songid`、`vid`）以及 `y.qq.com/n/ryqq(_v2)/songDetail|mv/` 桌面页。默认开启交互式音质询问（标准 128k、高品质 320k、无损 FLAC、母带 Hi-Res），按可用档位依次降级；跨插件 API、LLM 工具等非交互入口自动按默认音质重建完整结果。免费曲可匿名获取低音质，会员曲与无损/母带需要带绿钻账号的 Cookie（应包含 `uin`）。平台默认开启（fork 需求），可在「平台管理」中关闭。

实现见 [qqmusic.py](core/parsers/qqmusic.py)。测试见 [test_qqmusic.py](tests/test_qqmusic.py)、[test_quality_prompt.py](tests/test_quality_prompt.py)。
