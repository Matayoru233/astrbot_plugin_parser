import json
import re
from typing import Any, ClassVar

from msgspec import Struct, convert, field

from astrbot.api import logger

from ..config import PluginConfig
from ..cookie import CookieJar
from ..data import SendGroup
from ..download import Downloader
from .base import BaseParser, ParseException, Platform, handle


class XHSParser(BaseParser):
    # 平台信息
    platform: ClassVar[Platform] = Platform(name="xhs", display_name="小红书")

    def __init__(self, config: PluginConfig, downloader: Downloader):
        super().__init__(config, downloader)
        self.mycfg = config.parser.xhs
        self.cookies = self.mycfg.cookies
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,"
                    "image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7"
                )
            }
        )
        self.ios_headers.update(
            {
                "origin": "https://www.xiaohongshu.com",
                "x-requested-with": "XMLHttpRequest",
                "sec-fetch-site": "same-origin",
                "sec-fetch-mode": "cors",
                "sec-fetch-dest": "empty",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="xiaohongshu.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
            self.ios_headers["cookie"] = self.cookiejar.cookies_str

    @handle("xhslink.com", r"xhslink\.com/[A-Za-z0-9._?%&+=/#@-]+")
    @handle("xhslink.cn", r"xhslink\.cn/[A-Za-z0-9._?%&+=/#@-]+")
    async def _parse_short_link(self, searched: re.Match[str]):
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, self.ios_headers)

    # https://www.xiaohongshu.com/discovery/item/68e8e3fa00000000030342ec?app_platform=android&ignoreEngage=true&app_version=9.6.0&share_from_user_hidden=true&xsec_source=app_share&type=normal&xsec_token=CBW9rwIV2qhcCD-JsQAOSHd2tTW9jXAtzqlgVXp6c52Sw%3D&author_share=1&xhsshare=QQ&shareRedId=ODs3RUk5ND42NzUyOTgwNjY3OTo8S0tK&apptime=1761372823&share_id=3b61945239ac403db86bea84a4f15124&share_channel=qq
    @handle(
        "xiaohongshu.com",
        r"(explore|discovery/item)/(?P<query>(?P<xhs_id>[0-9a-zA-Z]+)\?[A-Za-z0-9._%&+=/#@-]+)",
    )
    async def _parse_common(self, searched: re.Match[str]):
        xhs_domain = "https://www.xiaohongshu.com"
        query, xhs_id = searched.group("query", "xhs_id")

        try:
            return await self.parse_explore(f"{xhs_domain}/explore/{query}", xhs_id)
        except Exception as e:
            logger.warning(
                f"parse_explore failed, error: {e}, fallback to parse_discovery"
            )
            return await self.parse_discovery(f"{xhs_domain}/discovery/item/{query}")

    # 主页分享卡片：https://www.xiaohongshu.com/user/profile/69c4b6c8...?xhsshare=QQ
    # 短链跳到主页时也会落到这里（关键词按长度倒序，故优先于 xiaohongshu.com）。
    # 主页与合集不在支持范围，给出明确提示，避免把带 token 的原始 URL 发给用户。
    @handle(
        "xiaohongshu.com/user/profile",
        r"user/profile/(?P<uid>[0-9a-zA-Z]+)",
    )
    async def _parse_profile(self, searched: re.Match[str]):
        raise ParseException("暂不支持解析小红书个人主页，请分享单篇笔记")

    async def parse_explore(self, url: str, xhs_id: str):
        async with self.session.get(url, headers=self.headers) as resp:
            html = await resp.text()
            logger.debug(f"url: {resp.url} | status: {resp.status}")

        json_obj = self._extract_initial_state_json(html)

        # ["note"]["noteDetailMap"][xhs_id]["note"]
        note_data = (
            json_obj.get("note", {})
            .get("noteDetailMap", {})
            .get(xhs_id, {})
            .get("note", {})
        )
        if not note_data:
            raise ParseException("can't find note detail in json_obj")

        class Image(Struct):
            urlDefault: str

        class User(Struct):
            nickname: str
            avatar: str

        class NoteDetail(Struct):
            type: str
            title: str
            desc: str
            user: User
            time: int | None = None
            imageList: list[Image] = field(default_factory=list)
            video: Video | None = None

            @property
            def nickname(self) -> str:
                return self.user.nickname

            @property
            def avatar_url(self) -> str:
                return self.user.avatar

            @property
            def image_urls(self) -> list[str]:
                return [item.urlDefault for item in self.imageList]

            @property
            def video_url(self) -> str | None:
                if self.type != "video" or not self.video:
                    return None
                return self.video.video_url

        note_detail = convert(note_data, type=NoteDetail)

        contents = []
        # 添加视频内容
        if video_url := note_detail.video_url:
            # 使用第一张图片作为封面
            cover_url = note_detail.image_urls[0] if note_detail.image_urls else None
            contents.append(self.create_video_content(video_url, cover_url))

        # 添加图片内容
        elif image_urls := note_detail.image_urls:
            contents.extend(self.create_image_contents(image_urls))

        # 构建作者
        author = self.create_author(note_detail.nickname, note_detail.avatar_url)

        # 正文卡片总览 + 媒体（图片/视频）：多内容时由 sender 自动合并转发
        card_text = self._clean_topic_marks(note_detail.desc)
        if not (note_detail.title or card_text):
            card_text = self.card_text_or_placeholder(None, contents, "笔记")
        send_groups: list[SendGroup] = []
        if note_detail.title or card_text:
            send_groups.append(SendGroup(contents=[], render_card=True))
        if contents:
            send_groups.append(SendGroup(contents=list(contents)))

        return self.result(
            title=note_detail.title,
            text=card_text or None,
            author=author,
            contents=contents,
            send_groups=send_groups,
            timestamp=note_detail.time // 1000 if note_detail.time else None,
            url=url,
        )

    async def parse_discovery(self, url: str):
        async with self.session.get(
            url,
            headers=self.ios_headers,
            allow_redirects=True,
        ) as resp:
            html = await resp.text()

        json_obj = self._extract_initial_state_json(html)
        note_data = json_obj.get("noteData")
        if not note_data:
            raise ParseException("can't find noteData in json_obj")
        preload_data = note_data.get("normalNotePreloadData", {})
        note_data = note_data.get("data", {}).get("noteData", {})
        if not note_data:
            raise ParseException("can't find noteData in noteData.data")

        class Image(Struct):
            url: str
            urlSizeLarge: str | None = None

        class User(Struct):
            nickName: str
            avatar: str

        class NoteData(Struct):
            type: str
            title: str
            desc: str
            user: User
            time: int
            lastUpdateTime: int
            imageList: list[Image] = []  # 有水印
            video: Video | None = None

            @property
            def image_urls(self) -> list[str]:
                return [item.url for item in self.imageList]

            @property
            def video_url(self) -> str | None:
                if self.type != "video" or not self.video:
                    return None
                return self.video.video_url

        class NormalNotePreloadData(Struct):
            title: str
            desc: str
            imagesList: list[Image] = []  # 无水印, 但只有一只，用于视频封面

            @property
            def image_urls(self) -> list[str]:
                return [item.urlSizeLarge or item.url for item in self.imagesList]

        note_data = convert(note_data, type=NoteData)

        contents = []
        if video_url := note_data.video_url:
            if preload_data:
                preload_data = convert(preload_data, type=NormalNotePreloadData)
                img_urls = preload_data.image_urls
            else:
                img_urls = note_data.image_urls
            contents.append(self.create_video_content(video_url, img_urls[0]))
        elif img_urls := note_data.image_urls:
            contents.extend(self.create_image_contents(img_urls))

        # 正文卡片总览 + 媒体（图片/视频）：多内容时由 sender 自动合并转发
        card_text = self._clean_topic_marks(note_data.desc)
        if not (note_data.title or card_text):
            card_text = self.card_text_or_placeholder(None, contents, "笔记")
        send_groups: list[SendGroup] = []
        if note_data.title or card_text:
            send_groups.append(SendGroup(contents=[], render_card=True))
        if contents:
            send_groups.append(SendGroup(contents=list(contents)))

        return self.result(
            title=note_data.title,
            author=self.create_author(note_data.user.nickName, note_data.user.avatar),
            contents=contents,
            text=card_text or None,
            send_groups=send_groups,
            timestamp=note_data.time // 1000,
            url=url,
        )

    @staticmethod
    def _clean_topic_marks(text: str | None) -> str | None:
        """去掉标签里的 [话题] 装饰，小红书把它渲染成 UI 元素而非正文内容。

        「#krkrdkdk[话题]#」→「#krkrdkdk#」
        """
        if not text:
            return text
        # 只删紧跟 # 的装饰标记，避免误伤正文里正常出现的「[话题]」
        return re.sub(r"\[话题\](?=#)", "", text)

    def _extract_initial_state_json(self, html: str) -> dict[str, Any]:
        marker = "window.__INITIAL_STATE__="
        idx = html.find(marker)
        if idx < 0:
            raise ParseException("小红书分享链接失效或内容已删除")

        text = html[idx + len(marker) :].lstrip()
        # JS 的 undefined 不是合法 JSON：仅当它出现在值的位置时替换为 null，
        # 避免误改字符串内容中出现的同名文本
        text = re.sub(r"(?<=[:\[,])\s*undefined\s*(?=[,\]}])", "null", text)

        try:
            # raw_decode 只解析开头的第一个 JSON 值，忽略其后的 </script> 等残余
            obj, _ = json.JSONDecoder().raw_decode(text)
        except json.JSONDecodeError as exc:
            snippet = text[max(0, exc.pos - 60) : exc.pos + 60]
            logger.warning(
                f"小红书 JSON 解析失败（第 {exc.pos} 字符，{exc.msg}）: ...{snippet!r}..."
            )
            raise ParseException(
                f"小红书数据解析失败（页面结构可能已变更）：{exc.msg}"
            ) from exc
        return obj


class Stream(Struct):
    h264: list[dict[str, Any]] | None = None
    h265: list[dict[str, Any]] | None = None
    av1: list[dict[str, Any]] | None = None
    h266: list[dict[str, Any]] | None = None


class Media(Struct):
    stream: Stream


class Video(Struct):
    media: Media

    @property
    def video_url(self) -> str | None:
        stream = self.media.stream

        # h264 有水印，h265 无水印
        if stream.h265:
            return stream.h265[0]["masterUrl"]
        elif stream.h264:
            return stream.h264[0]["masterUrl"]
        elif stream.av1:
            return stream.av1[0]["masterUrl"]
        elif stream.h266:
            return stream.h266[0]["masterUrl"]
        return None
