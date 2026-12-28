# 插件开发规则

本文适用于 `data/plugins/astrbot_plugin_parser/`。若与 AstrBot 根目录的 `AGENTS.md` 冲突，遵循根目录规则。详细开发说明见 [DEVELOPMENT.md](DEVELOPMENT.md)，各平台特有行为见 [PARSERS.md](PARSERS.md)。修改解析器时先查阅对应条目，并随行为变化更新说明。

## 实现边界

- 解析和搜索不得引入或调用浏览器作为运行时依赖，包括 Playwright、Selenium、Puppeteer、本机已安装的浏览器、无头浏览器和远程浏览器服务。若未确认可用的非浏览器接入方式，先向维护者说明限制，再讨论实现。
- 禁止在通用逻辑中引入或承载单个平台的特化逻辑。平台专属的请求、凭据、状态判断和提示文案只能放在对应的平台模块，并通过共享接口接入通用流程。
- 现有共享接口无法满足需求时，先向维护者说明缺口，再讨论接口扩展方案。
- 优先复用 `core/models/`、`core/downloaders/`、`core/utils/` 和 `BaseParser` 的已有能力。
- 解析器配置用于来源访问和采集。解析结果保留正文、媒体及其顺序。聊天中的内容筛选、数量限制、排版和格式转换由发送器统一处理。

## 平台接入

- 在 `core/parsers/` 实现并注册解析器。在 `core/config.py` 和 `_conf_schema.json` 同步声明平台配置与初始条目，配置键、`__template_key` 和 `Platform.name` 保持一致。
- 新增平台的初始配置使用 `enable: false`。新增配置字段时，同步更新 `ParserItem` 和对应的 schema 模板。
- 链接处理复用 `@handle`、`BaseParser` 和现有结果模型。搜索候选提供可被现有解析规则处理的 URL。
- 新增或修改解析行为时，优先使用现有测试 fixtures，并为新增行为或回归风险补充离线测试。只有明确运行在线冒烟测试时，才访问真实平台。

## 评论采集

- 将评论数量约束下推到请求阶段。平台支持页大小或条数参数时，使用 `collection.max_comments` 请求首批一级评论。接口仅提供固定页大小时，读取默认首批。`0` 表示跳过独立的评论采集请求。
- 使用 `collection.fetch_comment_replies` 控制专门补取楼中楼的后续请求。
- 解析阶段保留正文响应内嵌的评论，以及评论接口实际返回的全部有效评论和楼中楼。`Post.comment_count` 记录平台报告的评论总数，缺失时保留 `None`。发送器按 `collection.max_comments` 限制聊天展示的一级评论数，保留选中评论的楼中楼和平台报告的总数。其他消费端读取完整的采集结果。

## 搜索、WebUI 与说明

- 搜索是解析器的可选能力。覆盖 `BaseParser.search()` 并返回 `list[Post]`，将尚未加载的正文设为 `None`。只在确有平台专属需求时新增平台配置。
- 将搜索候选数量约束下推到请求阶段。支持页大小或条数参数的平台使用 `count` 作为请求量。固定页大小的接口保留平台返回的整页，需逐页扫描或跟随游标时，在完整处理当前响应后判断是否继续请求。保留所请求批次中的全部有效候选。聊天生成候选卡时按 `collection.search_count` 限制每页展示和选择范围，WebUI 按需追加平台返回的整页。
- 搜索封面填入 `Post.cover`，通过解析器下载器创建 `MediaSource`，由服务端按需加载。
- WebUI 变更同步更新 `core/web_controller.py`、`views/parser/` 及对应测试。新增用户可见的平台或搜索能力时，同步更新 README 适配矩阵和 `CHANGELOG.md`。
- README 适配矩阵的「备注」只简短补充左侧各列和图例未表达的范围、限制或前置条件。没有补充信息时留空。
