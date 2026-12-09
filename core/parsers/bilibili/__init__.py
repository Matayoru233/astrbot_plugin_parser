from contextlib import suppress
from re import Match
from sys import platform as sys_platform
from typing import ClassVar
from urllib.parse import urlparse

from bilibili_api import get_selected_client, request_settings, select_client
from bilibili_api.exceptions import ApiException
from bilibili_api.opus import Opus
from bilibili_api.video import Video, VideoCodecs, VideoQuality
from msgspec import ValidationError, convert

from astrbot.api import logger

from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import DownloadException, DurationLimitException
from ...models import (
    AudioContent,
    Author,
    Content,
    GraphicsContent,
    ImageContent,
    MediaSource,
    ParseResult,
    Platform,
    SearchResult,
    SendGroup,
    VideoContent,
)
from ..base import BaseParser, ParseException, handle
from .api import BilibiliApiClient
from .common import VIDEO_BASE_URL, WEB_BASE_URL
from .dynamic import DynamicData, DynamicInfo
from .login import BilibiliLogin

BLOCKED_PCDN_DOMAINS = (
    "mcdn.bilivideo.com",
    "mcdn.bilivideo.cn",
    "szbdyd.com",
    "mountaintoys.cn",
    "nexusedgeio.com",
    "ahdohpiechei.com",
    # 第三方 PCDN 节点：分片常下到一半被掐断（ContentLengthError）
    "solseed.cn",
)

_VIDEO_PAGE_QUERY = (
    r"/?(?:\?(?:[^&#\s<>\"'()\[\]，。；！？）】》」』]*&)*?"
    r"p=(?P<page_num>[0-9]{1,3})(?=$|[&#\s<>\"'()\[\]，。；！？）】》」』]))?"
)


def _is_pcdn_url(url: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in BLOCKED_PCDN_DOMAINS)
    except Exception:
        return False


class _StreamURL(str):
    """Primary URL plus ordered fallback candidates.

    Kept as a ``str`` for compatibility with callers that only need the first
    URL, while allowing the download path to retry backup CDN nodes.
    """

    candidates: tuple[str, ...]

    def __new__(cls, value: str, candidates: list[str]):
        obj = super().__new__(cls, value)
        obj.candidates = tuple(candidates)
        return obj


def _stream_candidates(stream, filter_pcdn: bool) -> list[str]:
    original_url = stream.url
    backup_urls = getattr(stream, "backup_url", []) or []
    all_urls = [url for url in (original_url, *backup_urls) if url]
    if not filter_pcdn:
        return list(dict.fromkeys(all_urls))
    clean_urls = [url for url in all_urls if not _is_pcdn_url(url)]
    pcdn_urls = [url for url in all_urls if _is_pcdn_url(url)]
    return list(dict.fromkeys([*clean_urls, *pcdn_urls]))


def _select_stream_url(stream, filter_pcdn: bool) -> _StreamURL:
    candidates = _stream_candidates(stream, filter_pcdn)
    if not candidates:
        return _StreamURL("", [])
    return _StreamURL(candidates[0], candidates)


class BilibiliParser(BaseParser):
    """Bilibli 解析器"""

    platform: ClassVar[Platform] = Platform(name="bilibili", display_name="B站")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        if get_selected_client()[0] == "curl_cffi":
            # On Windows curl_cffi can miss reachable IPv4 records for Bilibili.
            if sys_platform == "win32":
                select_client("aiohttp")
            else:
                request_settings.set("impersonate", "chrome131")
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.bilibili
        self.headers.update(
            {
                "Referer": f"{WEB_BASE_URL}/",
                "Origin": WEB_BASE_URL,
            }
        )

        self.video_quality = getattr(
            VideoQuality, str(self.mycfg.video_quality).upper(), VideoQuality._720P
        )
        self.video_codecs = [
            getattr(VideoCodecs, str(c).upper(), VideoCodecs.AVC)
            for c in (self.mycfg.video_codec_list or ["AVC"])
        ]
        self.login = BilibiliLogin(config)
        self.login_flow = self.login.run
        self.api_client = BilibiliApiClient(
            lambda: self.session,
            self.login,
            self.headers,
            retry_times=config.network.download_retry_times,
        )
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[SearchResult]:
        """Search Bilibili videos and return normalized parser results.

        Args:
            keyword: Search phrase.
            page: One-based result page.
            count: Maximum number of results.

        Returns:
            Search results that can be parsed by their video URLs.
        """
        search_count = count if count > 0 else (self.mycfg.search_count or 18)
        return await self.api_client.search_videos(
            keyword, page=page, count=search_count
        )

    def search_thumbnail(self, result: SearchResult) -> ImageContent | None:
        if not result.thumbnail:
            return None
        headers = self.headers.copy()
        headers["Referer"] = "https://search.bilibili.com"
        return ImageContent(
            self.downloader.download_img(result.thumbnail, headers=headers)
        )

    @handle("b23.tv", r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[A-Za-z\d\._?%&+\-=/#]+")
    async def _parse_short_link(self, searched: Match[str]):
        """解析短链"""
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, headers=self.headers)

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/BV",
        r"bilibili\.com/(?:(?:video|[a-z]{2}(?:-[A-Za-z0-9]+)?)/)*"
        r"(?P<bvid>BV[0-9a-zA-Z]{10})" + _VIDEO_PAGE_QUERY,
    )
    async def _parse_bv(self, searched: Match[str]):
        """解析视频信息"""
        bvid = str(searched.group("bvid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(bvid=bvid, page_num=page_num)

    @handle("bm", r"^bm(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s(?P<page_num>\d{1,3}))?$")
    async def _parse_bv_bm(self, searched: Match[str]):
        bvid = searched.group("bvid")
        page = int(searched.group("page_num") or 1)
        _, a_url = await self.extract_download_urls(bvid=bvid, page_index=page - 1)
        if not a_url:
            raise ParseException("未找到音频链接")
        audio = AudioContent(self.downloader.download_audio(a_url))
        # 签名 CDN 直链里带服务器出口 IP 和登录账号 UID，不能当结果链接发进群；
        # 卡片/消息里的来源统一用视频页地址。
        page_url = f"https://www.bilibili.com/video/{bvid}"
        if page > 1:
            page_url = f"{page_url}?p={page}"
        return self.result(
            title=f"BiliBili_audio_{bvid}",
            contents=[audio],
            url=page_url,
        )

    @handle("av", r"^av(?P<avid>\d{6,})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "/av",
        r"bilibili\.com/(?:(?:video|[a-z]{2}(?:-[A-Za-z0-9]+)?)/)*"
        r"av(?P<avid>\d{6,})" + _VIDEO_PAGE_QUERY,
    )
    async def _parse_av(self, searched: Match[str]):
        """解析视频信息"""
        avid = int(searched.group("avid"))
        page_num = int(searched.group("page_num") or 1)

        return await self.parse_video(avid=avid, page_num=page_num)

    @handle("/dynamic/", r"bilibili\.com/dynamic/(?P<dynamic_id>\d+)")
    @handle("t.bili", r"t\.bilibili\.com/(?P<dynamic_id>\d+)")
    async def _parse_dynamic(self, searched: Match[str]):
        """解析动态信息"""
        dynamic_id = int(searched.group("dynamic_id"))
        return await self.parse_dynamic(dynamic_id)

    @handle("live.bili", r"live\.bilibili\.com/(?P<room_id>\d+)")
    async def _parse_live(self, searched: Match[str]):
        """解析直播信息"""
        room_id = int(searched.group("room_id"))
        return await self.parse_live(room_id)

    @handle("/favlist", r"favlist\?fid=(?P<fav_id>\d+)")
    async def _parse_favlist(self, searched: Match[str]):
        """解析收藏夹信息"""
        fav_id = int(searched.group("fav_id"))
        return await self.parse_favlist(fav_id)

    @handle("/read/", r"bilibili\.com/read/cv(?P<read_id>\d+)")
    async def _parse_read(self, searched: Match[str]):
        """解析专栏信息"""
        read_id = int(searched.group("read_id"))
        return await self.parse_read_with_opus(read_id)

    @handle("/opus/", r"bilibili\.com/opus/(?P<opus_id>\d+)")
    async def _parse_opus(self, searched: Match[str]):
        """解析图文动态信息"""
        opus_id = int(searched.group("opus_id"))
        return await self.parse_opus(opus_id)

    async def parse_video(
        self,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_num: int = 1,
    ):
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_num (int): 页码
        """

        from .video import AIConclusion, VideoInfo

        video = await self._get_video(bvid=bvid, avid=avid)
        # 转换为 msgspec struct
        video_info = convert(await video.get_info(), VideoInfo)
        # 获取简介
        text = f"简介: {video_info.desc}" if video_info.desc else ""
        # up
        author = Author(
            video_info.owner.name,
            avatar=self.downloader.download_img(video_info.owner.face)
            if video_info.owner.face
            else None,
        )
        # 处理分 p
        page_info = video_info.extract_info_with_page(page_num)

        ai_summary = ""
        if self.login._credential:
            with suppress(Exception):
                cid = await video.get_cid(page_info.index)
                ai_conclusion = await video.get_ai_conclusion(cid)
                ai_conclusion = convert(ai_conclusion, AIConclusion)
                ai_summary = ai_conclusion.summary

        url = f"{VIDEO_BASE_URL}/{video_info.bvid}"
        url += f"?p={page_info.index + 1}" if page_info.index > 0 else ""

        # 视频下载 task
        async def download_video():
            output_path = self.cfg.temp_dir / f"{video_info.bvid}-{page_num}.mp4"
            if output_path.exists():
                return output_path
            v_url, a_url = await self.extract_download_urls(
                video=video, page_index=page_info.index
            )
            if page_info.duration > self.cfg.max_duration:
                raise DurationLimitException
            v_candidates = getattr(v_url, "candidates", (v_url,))
            a_candidates = (
                getattr(a_url, "candidates", (a_url,)) if a_url else ()
            )
            last_error: Exception | None = None
            for index, candidate in enumerate(v_candidates):
                audio_url = (
                    a_candidates[min(index, len(a_candidates) - 1)]
                    if a_candidates
                    else None
                )
                try:
                    if audio_url is not None:
                        result = await self.downloader.download_av_and_merge(
                            candidate, audio_url, output_path=output_path
                        )
                    else:
                        source.url = candidate
                        result = await self.downloader.streamd(
                            candidate, file_name=output_path.name
                        )
                    source.url = candidate
                    return result
                except Exception as exc:
                    last_error = exc
                    logger.warning(
                        f"B站下载节点失败，尝试备用节点 ({index + 1}/"
                        f"{len(v_candidates)}): {candidate}"
                    )
            raise DownloadException("B站所有下载节点均失败") from last_error

        source = MediaSource(download_video)
        dimensions = None
        if (dimension := page_info.dimension) is not None:
            width, height = dimension.width, dimension.height
            if width is not None and height is not None and min(width, height) > 0:
                dimensions = (width, height)
        video_content = VideoContent(
            source,
            cover=self.downloader.download_img(page_info.cover)
            if page_info.cover
            else None,
            duration=page_info.duration,
            title=page_info.part_title or "",
            dimensions=dimensions,
        )

        return self.result(
            url=url,
            title=page_info.title,
            timestamp=page_info.timestamp,
            text=text,
            author=author,
            contents=[video_content],
            extra={"info": ai_summary} if ai_summary else {},
        )

    async def parse_dynamic(self, dynamic_id: int) -> ParseResult:
        """Fetch a Bilibili dynamic post and resolve its content.

        Args:
            dynamic_id: Identifier of the dynamic post.

        Returns:
            The parsed dynamic post.
        """
        from bilibili_api.dynamic import Dynamic

        dynamic = Dynamic(dynamic_id, await self.login.credential)
        if await dynamic.is_article():
            result = await self._parse_opus_obj(dynamic.turn_to_opus())
            result.url = f"https://t.bilibili.com/{dynamic_id}"
            return result
        dynamic_info = convert(await dynamic.get_info(), DynamicData).item
        return await self._parse_dynamic_info(dynamic_info)

    async def _parse_dynamic_info(self, dynamic_info: DynamicInfo) -> ParseResult:
        """Resolve a dynamic post and any embedded original post.

        Args:
            dynamic_info: Details of the post to render.

        Returns:
            The post with lazy media and its original post, if available.
        """
        author = Author(
            dynamic_info.name,
            avatar=self.downloader.download_img(dynamic_info.avatar)
            if dynamic_info.avatar
            else None,
        )

        contents: list[Content] = []
        extra = {}
        major = dynamic_info.modules.major
        if major and major.type == "MAJOR_TYPE_ARCHIVE" and major.archive:
            if bvid := major.archive.bvid:
                try:
                    video = await self.parse_video(bvid=bvid)
                    contents.extend(video.video_contents)
                    extra = video.extra
                except (ApiException, OSError, ValidationError, ParseException) as exc:
                    logger.warning(
                        f"Could not resolve video {bvid} in a dynamic post: {exc}"
                    )

        if not contents:
            for image in dynamic_info.images:
                width, height = image.width, image.height
                contents.append(
                    ImageContent(
                        self.downloader.download_img(image.url),
                        dimensions=(width, height)
                        if width and height and min(width, height) > 0
                        else None,
                    )
                )

        repost = None
        if (
            dynamic_info.type == "DYNAMIC_TYPE_FORWARD"
            and (original := dynamic_info.orig)
            and original.get("visible", True)
            and original.get("type") != "DYNAMIC_TYPE_NONE"
        ):
            repost = await self._parse_dynamic_info(convert(original, DynamicInfo))

        text = dynamic_info.text or ""
        send_groups = []
        if repost or (text and contents):
            media = contents + (repost.contents if repost else [])
            if media:
                send_groups.append(SendGroup(contents=media))

        return self.result(
            url=f"https://t.bilibili.com/{dynamic_info.id_str}",
            title=dynamic_info.title or "",
            text=text,
            timestamp=dynamic_info.timestamp,
            author=author,
            contents=contents,
            send_groups=send_groups,
            extra=extra,
            repost=repost,
        )

    async def parse_opus(self, opus_id: int):
        """解析图文动态信息

        Args:
            opus_id (int): 图文动态 id
        """
        opus = Opus(opus_id, await self.login.credential)
        return await self._parse_opus_obj(opus)

    async def parse_read_with_opus(self, read_id: int):
        """解析专栏信息, 使用 Opus 接口
        Args:
            read_id (int): 专栏 id
        """
        from bilibili_api.article import Article

        article = Article(read_id)
        return await self._parse_opus_obj(await article.turn_to_opus())

    async def _parse_opus_obj(self, bili_opus: Opus):
        """解析图文动态信息
        Args:
            opus_id (int): 图文动态 id
        Returns:
            ParseResult: 解析结果
        """
        from .opus import ImageNode, OpusItem, TextNode

        opus_info = await bili_opus.get_info()
        if not isinstance(opus_info, dict):
            raise ParseException("获取图文动态信息失败")
        # 转换为结构体
        opus_data = convert(opus_info, OpusItem)
        logger.debug(f"opus_data: {opus_data}")
        name, avatar_url = opus_data.name_avatar
        author = Author(
            name,
            avatar=self.downloader.download_img(avatar_url) if avatar_url else None,
        )
        # 按顺序处理图文内容（参考 parse_read 的逻辑）
        contents: list[Content] = []
        current_text = ""
        for node in opus_data.gen_text_img():
            if isinstance(node, ImageNode):
                width, height = node.width, node.height
                dimensions = (
                    (width, height)
                    if width is not None
                    and height is not None
                    and min(width, height) > 0
                    else None
                )
                contents.append(
                    GraphicsContent(
                        self.downloader.download_img(node.url),
                        text=current_text.strip(),
                        alt=node.alt or "",
                        dimensions=dimensions,
                    )
                )
                current_text = ""
            elif isinstance(node, TextNode):
                current_text += node.text
        return self.result(
            title=opus_data.title or "",
            author=author,
            timestamp=opus_data.timestamp,
            contents=contents,
            text=current_text.strip(),
            # Keep text and images in their parsed order.
            send_groups=([SendGroup(contents=contents)] if contents else []),
        )

    async def parse_live(self, room_id: int):
        """解析直播信息

        Args:
            room_id (int): 直播 id

        Returns:
            ParseResult: 解析结果
        """
        from bilibili_api.live import LiveRoom

        from .live import RoomData

        room = LiveRoom(room_display_id=room_id, credential=await self.login.credential)
        info_dict = await room.get_room_info()

        room_data = convert(info_dict, RoomData)
        contents: list[Content] = []
        # 下载封面
        if cover := room_data.cover:
            cover_task = self.downloader.download_img(cover)
            contents.append(ImageContent(cover_task))

        # 下载关键帧
        if keyframe := room_data.keyframe:
            keyframe_task = self.downloader.download_img(keyframe)
            contents.append(ImageContent(keyframe_task))

        author = Author(
            room_data.name,
            avatar=self.downloader.download_img(room_data.avatar)
            if room_data.avatar
            else None,
        )

        url = f"{WEB_BASE_URL}/blackboard/live/live-activity-player.html?enterTheRoom=0&cid={room_id}"
        return self.result(
            url=url,
            title=room_data.title,
            text=room_data.detail,
            contents=contents,
            author=author,
        )

    async def parse_favlist(self, fav_id: int):
        """解析收藏夹信息

        Args:
            fav_id (int): 收藏夹 id

        Returns:
            list[GraphicsContent]: 图文内容列表
        """
        from bilibili_api.favorite_list import get_video_favorite_list_content

        from .favlist import FavData

        # 只会取一页，20 个
        fav_dict = await get_video_favorite_list_content(fav_id)

        if fav_dict["medias"] is None:
            raise ParseException("收藏夹内容为空, 或被风控")

        favdata = convert(fav_dict, FavData)

        return self.result(
            title=favdata.title,
            timestamp=favdata.timestamp,
            author=Author(
                favdata.info.upper.name,
                avatar=self.downloader.download_img(favdata.info.upper.face)
                if favdata.info.upper.face
                else None,
            ),
            contents=[
                GraphicsContent(
                    self.downloader.download_img(fav.cover),
                    text=fav.desc,
                )
                for fav in favdata.medias
            ],
        )

    async def _get_video(
        self, *, bvid: str | None = None, avid: int | None = None
    ) -> Video:
        """解析视频信息

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
        """
        if avid:
            return Video(aid=avid, credential=await self.login.credential)
        elif bvid:
            return Video(bvid=bvid, credential=await self.login.credential)
        else:
            raise ParseException("avid 和 bvid 至少指定一项")

    async def extract_download_urls(
        self,
        video: Video | None = None,
        *,
        bvid: str | None = None,
        avid: int | None = None,
        page_index: int = 0,
    ) -> tuple[str, str | None]:
        """解析视频下载链接

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_index (int): 页索引 = 页码 - 1
        """

        from bilibili_api.video import (
            AudioStreamDownloadURL,
            MP4StreamDownloadURL,
            VideoDownloadURLDataDetecter,
            VideoStreamDownloadURL,
        )

        if video is None:
            video = await self._get_video(bvid=bvid, avid=avid)

        # 获取下载数据。部分接口把 dash 包在 video_info 里，也可能返回 dash=null；
        # 两种都兼容，避免直接在 None 上取 video 崩掉。
        download_url_data = await video.get_download_url(page_index=page_index)
        if not isinstance(download_url_data, dict):
            raise DownloadException("B站返回的下载数据格式异常")
        stream_source = download_url_data.get("video_info") or download_url_data
        if not isinstance(stream_source, dict):
            raise DownloadException("B站返回的视频流数据格式异常")
        # Normalize hvc1 streams so bilibili-api can recognize them as HEV.
        for video_data in (stream_source.get("dash") or {}).get("video", []) or []:
            if not isinstance(video_data, dict):
                continue
            codecs = video_data.get("codecs", "")
            if isinstance(codecs, str) and codecs.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codecs}"
        detecter = VideoDownloadURLDataDetecter(stream_source)
        streams = detecter.detect_best_streams(
            video_max_quality=self.video_quality,
            codecs=self.video_codecs,
            no_dolby_video=True,
            no_hdr=True,
        )
        if not streams:
            # HTML5 / 部分老视频只给 durl，没有 dash；仍按普通 MP4 下载。
            durl_urls = [
                item.get("url")
                for item in (stream_source.get("durl") or [])
                if isinstance(item, dict) and item.get("url")
            ]
            if durl_urls:
                return _StreamURL(durl_urls[0], durl_urls), None
            raise DownloadException("未找到可下载的视频流（可能是所选编码无对应流）")
        video_stream = streams[0]
        filter_pcdn = bool(getattr(self.mycfg, "block_pcdn", False))
        if isinstance(video_stream, MP4StreamDownloadURL):
            return _select_stream_url(video_stream, filter_pcdn), None
        if not isinstance(video_stream, VideoStreamDownloadURL):
            raise DownloadException("未找到可下载的视频流")
        logger.debug(
            f"视频流质量: {video_stream.video_quality.name}, 编码: {video_stream.video_codecs}"
        )

        audio_stream = streams[1] if len(streams) > 1 else None
        if not isinstance(audio_stream, AudioStreamDownloadURL):
            return _select_stream_url(video_stream, filter_pcdn), None
        logger.debug(f"音频流质量: {audio_stream.audio_quality.name}")
        return _select_stream_url(video_stream, filter_pcdn), _select_stream_url(
            audio_stream, filter_pcdn
        )
