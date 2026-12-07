import re
from datetime import datetime, timedelta, timezone
from itertools import chain
from typing import Any, ClassVar

from aiohttp import ClientError, ClientTimeout
from astrbot.api import logger
from bs4 import BeautifulSoup, Tag

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import ParseResult, Platform, SendGroup, TextContent
from ..utils.cookie import CookieJar
from .base import BaseParser, handle

_FAILURE_MESSAGE = "推特解析失败：多个解析源均无响应，请稍后再试"
"""三源（fxtwitter/vxtwitter/xdown）全挂时的统一提示，抛 ParseException
以服从 show_download_fail_tip 全局失败提示开关。"""


def extract_tweet_id(url: str) -> str | None:
    """从推文链接提取状态 ID，取不到时返回 None。

    链接可能带 /photo/1、/video/1 等后缀，用 rsplit 取最后一段会把 "1" 误当成 ID。
    """
    matched = re.search(r"/status/(\d+)", url)
    return matched.group(1) if matched else None


class XParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name="x", display_name="X")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.x
        self.headers.update(
            {
                "Accept": "application/json, text/plain, */*",
                "Content-Type": "application/x-www-form-urlencoded",
                "Origin": "https://xdown.app",
                "Referer": "https://xdown.app/",
            }
        )
        self.xdown_url = "https://xdown.app/api/ajaxSearch"
        self.cookiejar = CookieJar(config, self.mycfg, domain="xdown.app")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        # 媒体下载必须用一套干净的头：Twitter 的 CDN（video.twimg.com）
        # 会拒绝 Referer 为 xdown.app 的请求，直接返回 403。
        self.media_headers = {
            "Referer": "https://x.com/",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
        }

    async def _req_xdown_api(self, url: str) -> dict[str, Any]:
        async with self.session.post(
            url=self.xdown_url,
            data={"q": url, "lang": "zh-cn"},
            headers=self.headers,
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"xdown API {resp.status} {resp.reason}")
            return await resp.json()

    async def _fetcher_fx(self, url: str) -> dict[str, Any] | None:
        """fxtwitter：正文最完整（vxtwitter 会把长推文截断）。"""
        # 链接可能带 /photo/1、/video/1 等后缀，统一交给 extract_tweet_id 处理。
        tweet_id = extract_tweet_id(url)
        if not tweet_id:
            return None
        api = f"https://api.fxtwitter.com/i/status/{tweet_id}"
        try:
            async with self.session.get(
                api,
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.network.common_timeout),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug(f"fxtwitter 获取失败: {exc}")
            return None

        if not isinstance(data, dict) or data.get("code") != 200:
            return None
        return data.get("tweet") or None

    @staticmethod
    def _fx_to_vx_shape(tweet: dict[str, Any]) -> dict[str, Any]:
        """把 fxtwitter 的字段映射成 vxtwitter 的形状，复用既有的构建逻辑。"""
        author = tweet.get("author") or {}
        media = tweet.get("media") or {}

        media_extended: list[dict[str, Any]] = []
        for photo in media.get("photos") or []:
            if photo.get("url"):
                media_extended.append({"url": photo["url"], "type": "image"})
        for video in media.get("videos") or []:
            if video.get("url"):
                duration = video.get("duration") or 0
                media_extended.append(
                    {
                        "url": video["url"],
                        "type": "video",
                        "thumbnail_url": video.get("thumbnail_url"),
                        # fxtwitter 的 duration 单位为秒
                        "duration_millis": int(float(duration) * 1000),
                    }
                )

        return {
            "text": tweet.get("text"),
            "user_name": author.get("name"),
            "user_screen_name": author.get("screen_name"),
            "user_profile_image_url": author.get("avatar_url"),
            "date_epoch": tweet.get("created_timestamp"),
            "media_extended": media_extended,
            "hasMedia": bool(media_extended),
        }

    @handle(
        "twitter.com",
        (
            r"(?<![A-Za-z0-9.-])(?:(?:www|mobile)\.)?twitter\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/\d+"
        ),
    )
    @handle(
        "x.com",
        (
            r"(?<![A-Za-z0-9.-])(?:www\.)?x\.com/"
            r"(?:[A-Za-z0-9_]+/)*status/\d+"
        ),
    )
    async def _parse(self, searched: re.Match[str]) -> ParseResult:
        # 从匹配对象中获取原始URL
        url = f"https://{searched.group(0)}"

        # 首选 fxtwitter：正文完整，长推文不会被截断
        if fx_tweet := await self._fetcher_fx(url):
            result = await self._build_from_vx(self._fx_to_vx_shape(fx_tweet), url)
            if result:
                return result

        # 次选 vxtwitter：一次请求即可拿到正文、作者与媒体直链
        vx_data = await self._fetch_vx(url)
        if vx_data:
            result = await self._build_from_vx(vx_data, url)
            if result:
                return result

        # 兜底：xdown + HTML 解析
        resp = await self._req_xdown_api(url)
        if resp.get("status") != "ok":
            raise ParseException(_FAILURE_MESSAGE)

        html_content = resp.get("data")

        if html_content is None:
            raise ParseException(_FAILURE_MESSAGE)

        return self.parse_twitter_html(html_content, url)

    async def _fetch_vx(self, url: str) -> dict[str, Any] | None:
        """从 vxtwitter 获取推文数据（正文、作者、媒体直链）。"""
        tweet_id = extract_tweet_id(url)
        if not tweet_id:
            return None
        api = f"https://api.vxtwitter.com/i/status/{tweet_id}"
        try:
            async with self.session.get(
                api, proxy=self.proxy, timeout=ClientTimeout(total=15)
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug(f"vxtwitter 获取失败: {exc}")
            return None
        if not isinstance(data, dict) or data.get("error"):
            return None
        return data

    @staticmethod
    def _has_translatable_content(text: str) -> bool:
        """剥离链接、#标签、@提及与 emoji 后，是否仍存在可翻译的正文"""
        stripped = re.sub(r"https?://\S+|#\S+|@\w+", " ", text)
        return any(ch.isalpha() for ch in stripped)

    @staticmethod
    def _has_foreign_content(text: str) -> bool:
        """是否需要翻译：剔除链接、标签、提及、数字后仍有外文字符。

        纯中文推文不翻译；只要夹了外文（拉丁字母/假名/谚文/西里尔等）就翻译，
        让不懂该外文的读者也能看懂。直接检测字符比用汉字占比猜更准。
        """
        cleaned = re.sub(
            r"https?://\S+"
            r"|www\.\S+"
            r"|\b[\w-]+\.(?:com|cn|net|org|io|me|jp|co|tv|app)\b\S*"
            r"|#\S+"
            r"|@\w+"
            r"|\d+",
            " ",
            text,
        )
        return any(
            ch.isalpha() and not ("\u4e00" <= ch <= "\u9fff") for ch in cleaned
        )

    @staticmethod
    def _detect_language(text: str) -> str:
        """粗判推文原文语言，用于「翻译自xx」标题。

        仅作为兜底：大模型未按格式返回语言、或译文来自 Google 翻译却缺
        语言代码时使用。不引入语言识别库，按 Unicode 字符区判断。
        顺序很关键——日文里大量使用汉字，必须先判假名再判汉字，
        否则日文会被误认成中文。
        """
        if any("\u3040" <= ch <= "\u30ff" for ch in text):
            return "日文"
        if any("\uac00" <= ch <= "\ud7af" for ch in text):
            return "韩文"
        if any("\u0600" <= ch <= "\u06ff" for ch in text):
            return "阿拉伯文"
        if any("\u0400" <= ch <= "\u04ff" for ch in text):
            return "俄文"
        if any("\u0e00" <= ch <= "\u0e7f" for ch in text):
            return "泰文"
        if any("\u4e00" <= ch <= "\u9fff" for ch in text):
            return "中文"
        if any("a" <= ch.lower() <= "z" for ch in text):
            return "英文"
        return "外文"

    # Google 翻译返回的 ISO 639-1 代码 → 中文名
    _LANG_NAMES: ClassVar[dict[str, str]] = {
        "ja": "日文",
        "en": "英文",
        "ko": "韩文",
        "zh": "中文",
        "ru": "俄文",
        "th": "泰文",
        "ar": "阿拉伯文",
        "fr": "法文",
        "de": "德文",
        "es": "西班牙文",
        "pt": "葡萄牙文",
        "it": "意大利文",
        "nl": "荷兰文",
        "vi": "越南文",
        "id": "印尼文",
        "ms": "马来文",
        "tl": "菲律宾文",
        "fil": "菲律宾文",
        "hi": "印地文",
        "bn": "孟加拉文",
        "tr": "土耳其文",
        "pl": "波兰文",
        "uk": "乌克兰文",
        "fa": "波斯文",
        "he": "希伯来文",
        "el": "希腊文",
        "sv": "瑞典文",
        "no": "挪威文",
        "da": "丹麦文",
        "fi": "芬兰文",
        "cs": "捷克文",
        "ro": "罗马尼亚文",
        "hu": "匈牙利文",
        "bg": "保加利亚文",
        "my": "缅甸文",
        "km": "高棉文",
        "lo": "老挝文",
        "ta": "泰米尔文",
        "ur": "乌尔都文",
        "sr": "塞尔维亚文",
        "hr": "克罗地亚文",
        "sk": "斯洛伐克文",
        "sl": "斯洛文尼亚文",
        "lt": "立陶宛文",
        "lv": "拉脱维亚文",
        "et": "爱沙尼亚文",
        "ka": "格鲁吉亚文",
        "hy": "亚美尼亚文",
        "az": "阿塞拜疆文",
        "kk": "哈萨克文",
        "uz": "乌兹别克文",
        "mn": "蒙古文",
        "ne": "尼泊尔文",
        "si": "僧伽罗文",
    }

    # 大模型可能用英文名描述语言，做一层归一
    _LANG_EN_ALIAS: ClassVar[dict[str, str]] = {
        "japanese": "日文",
        "english": "英文",
        "korean": "韩文",
        "chinese": "中文",
        "russian": "俄文",
        "thai": "泰文",
        "arabic": "阿拉伯文",
        "french": "法文",
        "german": "德文",
        "spanish": "西班牙文",
        "portuguese": "葡萄牙文",
        "italian": "意大利文",
        "vietnamese": "越南文",
        "indonesian": "印尼文",
        "malay": "马来文",
        "filipino": "菲律宾文",
        "hindi": "印地文",
        "turkish": "土耳其文",
        "polish": "波兰文",
        "ukrainian": "乌克兰文",
        "dutch": "荷兰文",
        "greek": "希腊文",
        "hebrew": "希伯来文",
        "persian": "波斯文",
    }

    @classmethod
    def _normalize_lang(cls, raw: str) -> str | None:
        """把语言代码（ja / ja-JP）或各种写法（日语 / Japanese）统一成「xx文」。"""
        s = (raw or "").strip()
        if not s:
            return None
        # ISO 代码，可能带地区后缀：zh-CN、pt-BR
        base = s.lower().replace("_", "-").split("-")[0]
        if base in cls._LANG_NAMES:
            return cls._LANG_NAMES[base]
        # 英文写法
        if s.lower() in cls._LANG_EN_ALIAS:
            return cls._LANG_EN_ALIAS[s.lower()]
        # 中文写法：日语 → 日文，英文 → 英文
        if s.endswith("语"):
            return s[:-1] + "文"
        if s.endswith("文"):
            return s
        # 纯 ASCII 却两个表都没命中（如 unknown-xx）→ 视为无法识别，
        # 交由调用方回退到字符启发式；非 ASCII 的自由写法（如「吉尔吉斯文」）原样保留
        if base.isascii():
            return None
        return s

    async def _translate_by_llm(self, text: str) -> tuple[str, str | None] | None:
        """用用户已配置的大模型翻译，同时让模型标注原文语言。

        Returns:
            (译文, 语言名)；语言名可能为 None（模型未按格式标注）。
        """
        context = getattr(self, "context", None)
        if context is None:
            return None
        try:
            provider = context.get_using_provider()
        except Exception as exc:
            logger.debug(f"获取模型失败: {exc}")
            return None
        if provider is None:
            return None

        try:
            resp = await provider.text_chat(
                prompt=text,
                system_prompt=(
                    "你是一名翻译。把用户给出的内容翻译成自然、通顺的简体中文，"
                    "保留原文语气和口语感，不要翻译人名与标签（#hashtag）。\n"
                    "原文中若夹杂外文单词或短语（如产品名、技术术语），"
                    "请在中文译文中一并说明其含义，例如「Cursor（AI 编辑器）」；"
                    "已经是通用的外文缩写或人名则保留原样。\n"
                    "第一行只输出原文语言的中文名称，格式严格为【语言：xxx】，"
                    "例如【语言：中文】或【语言：日文】，不要写其它内容；"
                    "从第二行开始输出译文本身，不要解释、不要加引号或前缀。"
                    "如果原文已经是纯中文且没有外文词，译文部分原样返回。"
                ),
            )
        except Exception as exc:
            logger.debug(f"大模型翻译失败: {exc}")
            return None

        result = (getattr(resp, "completion_text", "") or "").strip()
        if not result:
            return None

        # 解析首行的语言标注并剥离，剥离失败则整段当译文（语言回退启发式判断）
        # 注意用贪婪匹配：非贪婪会在遇到「】」前就停下，把「日文」啃成「日」
        lang: str | None = None
        matched = re.match(
            r"^\s*[【\[]?\s*语言\s*[:：]\s*([^】\]\n]{1,20})\s*[】\]]?\s*\n?\s*",
            result,
        )
        if matched:
            candidate = self._normalize_lang(matched.group(1))
            stripped = result[matched.end() :].strip()
            # 只有译文非空才采纳这次剥离，避免把整段吃掉
            if candidate and stripped:
                lang = candidate
                result = stripped

        return (result, lang)

    async def _translate(self, text: str) -> tuple[str, str, str] | None:
        """把含外文的推文翻译成中文；纯中文或翻译失败时返回 None。

        优先使用大模型（质量更好，并让它标注原文语言），
        不可用时回退到 Google 翻译接口（用其返回的检测语言代码）。

        Returns:
            (译文, 原文语言名, 标题文案)。中英混杂的标题用「含外文 · 已译」，
            其余用「翻译自{语言}」。
        """
        if not text.strip():
            return None
        # 只有用户明确关闭时才跳过翻译；旧配置缺该字段时返回 None，仍按默认开启
        if getattr(self.mycfg, "enable_translate", None) is False:
            return None
        # 只有标签/提及/链接/emoji 时翻译没有意义（如「#バンドリ 🐹💙」）
        if not self._has_translatable_content(text):
            return None
        # 纯中文推文不翻译；只要夹了外文就翻译，让不懂的人也能看懂
        if not self._has_foreign_content(text):
            return None

        if translated := await self._translate_by_llm(text):
            body, lang = translated
            # 模型没按格式标注语言时，回退按字符区判断
            lang = lang or self._detect_language(text)
        else:
            translated = await self._translate_by_google(text)
            if not translated:
                return None
            body, lang = translated

        # 译文与原文一致说明没有可译内容，不附译文（防重复显示）
        if body.strip() == text.strip():
            return None

        title = "含外文 · 已译" if lang in ("中文", "汉文") else f"翻译自{lang}"
        return (body, lang, title)

    async def _translate_by_google(self, text: str) -> tuple[str, str] | None:
        """回退方案：Google 翻译公开端点。"""
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": "zh-CN",
            "dt": "t",
            "q": text[:4800],
        }
        try:
            async with self.session.get(
                "https://translate.googleapis.com/translate_a/single",
                params=params,
                proxy=self.proxy,
                timeout=ClientTimeout(total=12),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug(f"推特翻译失败: {exc}")
            return None

        if not isinstance(data, list) or len(data) < 3:
            return None
        lang_code = data[2] if isinstance(data[2], str) else ""
        if lang_code.startswith("zh"):
            return None

        segments = data[0] if isinstance(data[0], list) else []
        translated = "".join(
            seg[0] for seg in segments if isinstance(seg, list) and seg and seg[0]
        ).strip()
        if not translated:
            return None

        # Google 响应里带有检测到的源语言代码，优先采用；缺失时按字符启发式
        lang = self._normalize_lang(lang_code) or self._detect_language(text)
        return (translated, lang)

    async def _build_from_vx(self, data: dict[str, Any], url: str) -> ParseResult | None:
        """把 vxtwitter 的 JSON 转成 ParseResult。

        有正文时渲染成一张卡片（头像 + 昵称 + 正文 + 配图缩略），
        原始媒体再作为独立消息发送一次，避免长文在群里刷屏。
        """
        media_contents: list = []

        image_urls: list[str] = []
        for media in data.get("media_extended") or []:
            media_url = media.get("url")
            if not media_url:
                continue
            media_type = media.get("type")
            if media_type in {"video", "gif"}:
                duration = (media.get("duration_millis") or 0) / 1000
                media_contents.append(
                    self.create_video_content(
                        media_url,
                        media.get("thumbnail_url"),
                        duration,
                        headers=self.media_headers,
                    )
                )
            elif media_type == "image":
                image_urls.append(media_url)

        if image_urls:
            media_contents.extend(
                self.create_image_contents(image_urls, headers=self.media_headers)
            )

        text = (data.get("text") or "").strip()

        if not text and not media_contents:
            return None

        if not text:
            # 纯媒体推文（只发图的账号很常见）：没有正文也得出卡片，
            # 否则群里只看到几张图，不知道来源和作者
            text = self.card_text_or_placeholder("", media_contents, "推文")

        author_name = data.get("user_name")
        screen_name = data.get("user_screen_name")
        timestamp = data.get("date_epoch")
        author = self.create_author(
            author_name or "推特用户",
            avatar_url=data.get("user_profile_image_url"),
            description=f"@{screen_name}" if screen_name else None,
            headers=self.media_headers,
        )

        # 时间放在卡片最底部（extra 区块），与推特网页版的排版一致
        # 显式用东八区，避免容器跑在 UTC 时时间显示差 8 小时
        extra: dict[str, Any] = {}
        if isinstance(timestamp, (int, float)) and timestamp > 0:
            extra["info"] = datetime.fromtimestamp(
                timestamp, tz=timezone(timedelta(hours=8))
            ).strftime("%Y年%m月%d日 %H:%M")

        if text:
            # 含外文的推文附上译文：译文在上，原文在下
            translated = await self._translate(text)
            if translated:
                body, _lang, title = translated
                display_text = (
                    f"【{title}】\n{body}\n\n"
                    f"────────────────────\n\n"
                    f"【原文】\n{text}"
                )
            else:
                display_text = text

            # 正文走卡片渲染；媒体作为第二个分组单独发送。
            # 第一个分组内容为空，只触发卡片，避免文字被重复发送。
            send_groups = [SendGroup(contents=[], render_card=True)]
            if media_contents:
                send_groups.append(SendGroup(contents=list(media_contents)))
            return self.result(
                author=author,
                text=display_text,
                contents=media_contents,
                send_groups=send_groups,
                timestamp=timestamp,
                extra=extra,
                url=url,
            )

        return self.result(
            author=author,
            contents=media_contents,
            timestamp=timestamp,
            extra=extra,
            url=url,
        )

    def parse_twitter_html(
        self, html_content: str, url: str | None = None
    ) -> ParseResult:
        """解析 Twitter HTML 内容

        Args:
            html_content (str): Twitter HTML 内容

        Returns:
            ParseResult: 解析结果
        """
        soup = BeautifulSoup(html_content, "html.parser")

        # 初始化数据
        title = None
        cover_url = None
        video_url = None
        images_urls = []
        dynamic_urls = []

        # 1. 提取缩略图链接
        thumb_tag = soup.find("img")
        if isinstance(thumb_tag, Tag):
            if cover := thumb_tag.get("src"):
                cover_url = str(cover)

        # 2. 提取下载链接
        tw_button_tags = soup.find_all("a", class_="tw-button-dl")
        abutton_tags = soup.find_all("a", class_="abutton")
        for tag in chain(tw_button_tags, abutton_tags):
            if not isinstance(tag, Tag):
                continue
            href = tag.get("href")
            if href is None:
                continue

            href = str(href)
            text = tag.get_text(strip=True)
            if "下载 MP4" in text:
                video_url = href
                break
            elif "下载图片" in text:
                images_urls.append(href)
            elif "下载 gif" in text:
                dynamic_urls.append(href)

        # 3. 提取标题
        title_tag = soup.find("h3")
        if title_tag:
            title = title_tag.get_text(strip=True)

        # 简洁的构建方式
        contents = []

        # 添加视频内容
        if video_url:
            contents.append(
                self.create_video_content(
                    video_url, cover_url, headers=self.media_headers
                )
            )

        # 添加图片内容
        if images_urls:
            contents.extend(
                self.create_image_contents(images_urls, headers=self.media_headers)
            )

        # 添加动态内容
        if dynamic_urls:
            contents.extend(
                self.create_dynamic_contents(dynamic_urls, headers=self.media_headers)
            )

        return self.result(
            author=self.create_author("无用户名"),
            title=title,
            contents=contents,
            url=url,
        )
        # # 4. 提取Twitter ID
        # twitter_id_input = soup.find("input", {"id": "TwitterId"})
        # if (
        #     twitter_id_input
        #     and isinstance(twitter_id_input, Tag)
        #     and (value := twitter_id_input.get("value"))
        #     and isinstance(value, str)
        # ):
