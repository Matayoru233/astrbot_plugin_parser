import re
from datetime import datetime, timedelta, timezone
from itertools import chain
from typing import Any, ClassVar

from aiohttp import ClientError, ClientTimeout
from astrbot.api import logger
from bs4 import BeautifulSoup, Tag

from ..config import PluginConfig
from ..cookie import CookieJar
from ..data import ParseResult, Platform, SendGroup, TextContent
from ..download import Downloader
from .base import BaseParser, handle


class TwitterParser(BaseParser):
    platform: ClassVar[Platform] = Platform(name="twitter", display_name="推特")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.twitter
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
        # 复用与 _fetch_vx 一致的正则：链接可能带 /photo/1、/video/1 等后缀，
        # 用 rsplit 取最后一段会把 "1" 误当成推文 ID。
        matched = re.search(r"/status/(\d+)", url)
        if not matched:
            return None
        tweet_id = matched.group(1)
        api = f"https://api.fxtwitter.com/i/status/{tweet_id}"
        try:
            async with self.session.get(
                api,
                proxy=self.proxy,
                timeout=ClientTimeout(total=self.cfg.common_timeout),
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
            return self._failure_result(url)

        html_content = resp.get("data")

        if html_content is None:
            return self._failure_result(url)

        return self.parse_twitter_html(html_content, url)

    def _failure_result(self, url: str) -> ParseResult:
        """多个解析源都不可用时给用户一个明确反馈，而不是静默。"""
        return self.result(
            contents=[TextContent("推特解析失败：多个解析源均无响应，请稍后再试")],
            url=url,
        )

    async def _fetch_vx(self, url: str) -> dict[str, Any] | None:
        """从 vxtwitter 获取推文数据（正文、作者、媒体直链）。"""
        matched = re.search(r"/status/(\d+)", url)
        if not matched:
            return None
        api = f"https://api.vxtwitter.com/i/status/{matched.group(1)}"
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
    def _looks_chinese(text: str) -> bool:
        """粗判是否为中文，避免为中文推文白白请求翻译。

        - 含平假名/片假名 → 日文，需要翻译
        - 先剔除链接（域名里的字母会大幅稀释汉字占比：
          一条中英夹链接的推文，剔除前后占比可能是 0.58 → 0.84）
        - 剩余部分汉字占比过半即视为中文
        """
        if any("\u3040" <= ch <= "\u30ff" for ch in text):
            return False

        cleaned = re.sub(
            r"https?://\S+"
            r"|www\.\S+"
            r"|\b[\w-]+\.(?:com|cn|net|org|io|me|jp|co|tv|app)\b\S*",
            " ",
            text,
        )
        han = sum(1 for ch in cleaned if "\u4e00" <= ch <= "\u9fff")
        letters = sum(1 for ch in cleaned if ch.isalpha())
        if not letters:
            return False
        ratio = han / letters
        # 汉字占比过半：确定是中文
        # 短句夹杂英文产品名时占比会被拉低（如「今天试了 Google Antigravity」约 0.37），
        # 用汉字绝对数兜底
        return ratio >= 0.5 or (han >= 8 and ratio >= 0.3)

    async def _translate_by_llm(self, text: str) -> str | None:
        """用用户已配置的大模型翻译，质量优于机器翻译接口。"""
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
                    "保留原文语气和口语感，不要翻译人名与标签（#hashtag）。"
                    "只输出译文本身，不要解释、不要加引号或前缀。"
                    "如果原文已经是中文，原样返回。"
                ),
            )
        except Exception as exc:
            logger.debug(f"大模型翻译失败: {exc}")
            return None

        result = (getattr(resp, "completion_text", "") or "").strip()
        return result or None

    async def _translate(self, text: str) -> str | None:
        """翻译成中文。原文已是中文或翻译失败时返回 None。

        优先使用大模型（质量更好），不可用时回退到 Google 翻译接口。
        """
        if not text.strip():
            return None
        # 只有用户明确关闭时才跳过翻译；旧配置缺该字段时返回 None，仍按默认开启
        if getattr(self.mycfg, "enable_translate", None) is False:
            return None
        # 只有标签/提及/链接/emoji 时翻译没有意义（如「#バンドリ 🐹💙」）
        if not self._has_translatable_content(text):
            return None
        if self._looks_chinese(text):
            return None

        if translated := await self._translate_by_llm(text):
            return translated

        return await self._translate_by_google(text)

    async def _translate_by_google(self, text: str) -> str | None:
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
        lang = data[2] if isinstance(data[2], str) else ""
        if lang.startswith("zh"):
            return None

        segments = data[0] if isinstance(data[0], list) else []
        translated = "".join(
            seg[0] for seg in segments if isinstance(seg, list) and seg and seg[0]
        )
        return translated.strip() or None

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
            # 非中文推文附上译文：译文在上，原文在下
            translated = await self._translate(text)
            if translated:
                display_text = (
                    f"【译文】\n{translated}\n\n"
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

        # 推文正文以文本内容发送：title 仅在渲染卡片时使用，
        # 媒体直传模式下会丢失，这里显式附上。
        if title:
            contents.append(TextContent(title))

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
