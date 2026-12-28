import asyncio
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import replace
from itertools import chain
from re import Match
from sys import platform as sys_platform
from typing import ClassVar
from urllib.parse import urlparse

from bilibili_api import (
    Credential,
    get_selected_client,
    request_settings,
    select_client,
)
from bilibili_api.comment import (
    CommentResourceType,
    OrderType,
    get_comments,
    get_comments_lazy,
)
from bilibili_api.exceptions import ApiException, ResponseCodeException
from bilibili_api.opus import Opus
from bilibili_api.video import MP4StreamDownloadURL, Video, VideoCodecs, VideoQuality
from msgspec import ValidationError, convert

from astrbot.api import logger

from ...cache import Page, PagePosition
from ...config import PluginConfig
from ...constants import COMMON_HEADER
from ...downloaders import AiohttpDownloader
from ...exception import (
    ContentUnavailableError,
    DownloadException,
    DownloadLimitException,
    DurationLimitException,
    LoginRequiredError,
)
from ...models import (
    Author,
    Comment,
    CommentThread,
    Content,
    GalleryContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LiveRoomContent,
    MediaSource,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
    VideoContent,
)
from ...utils.comments import (
    catalog_comment_body,
    comment_media_url,
    parse_comment_count,
    parse_comment_id,
)
from ...utils.counts import parse_count
from ...utils.live_photo import live_photo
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
_COMMENT_MEDIA_DOMAINS = ("hdslb.com", "bilibili.com")
_LIVE_PHOTO_DOMAINS = (*_COMMENT_MEDIA_DOMAINS, "bilivideo.com", "bilivideo.cn")


def _is_pcdn_url(url: str) -> bool:
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
        return any(host == d or host.endswith("." + d) for d in BLOCKED_PCDN_DOMAINS)
    except Exception:
        return False


def _stream_urls(stream, entries: list[dict], filter_pcdn: bool) -> tuple[str, ...]:
    urls = [stream.url, *(getattr(stream, "backup_url", None) or [])]
    for entry in entries:
        if stream.url in (
            entry.get("base_url"),
            entry.get("baseUrl"),
            entry.get("url"),
        ):
            urls.extend(entry.get("backup_url") or entry.get("backupUrl") or [])

    candidates: list[str] = []
    for url in urls:
        if not url:
            continue
        parts = urlparse(url)
        host = parts.hostname or ""
        if parts.scheme == "http" and (
            host == "bilivideo.com" or host.endswith(".bilivideo.com")
        ):
            url = parts._replace(scheme="https").geturl()
        if url not in candidates:
            candidates.append(url)
    if filter_pcdn:
        return tuple(url for url in candidates if not _is_pcdn_url(url)) or tuple(
            candidates
        )
    return tuple(candidates)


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
        self.check_login = self.login.check
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.api_client = BilibiliApiClient(
            lambda: self.session,
            self.login,
            self.headers,
            retry_times=config.network.download_retry_times,
            platform=self.platform,
            downloader=self.downloader,
        )

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search Bilibili videos and return normalized parser results.

        Args:
            keyword: Search phrase.
            page: One-based result page.
            count: Requested batch size. Bilibili returns its default page size.

        Returns:
            Search results that can be parsed by their video URLs.
        """
        return await self.api_client.search_videos(keyword, page=page, count=count)

    @handle("b23.tv", r"b23\.tv/[A-Za-z\d\._?%&+\-=/#]+")
    @handle("bili2233", r"bili2233\.cn/[A-Za-z\d\._?%&+\-=/#]+")
    async def _parse_short_link(self, searched: Match[str]):
        """解析短链"""
        url = f"https://{searched.group(0)}"
        return await self.parse_with_redirect(url, headers=self.headers)

    @handle("BV", r"^(?P<bvid>BV[0-9a-zA-Z]{10})(?:\s)?(?P<page_num>\d{1,3})?$")
    @handle(
        "bilibili.com/list/watchlater",
        r"(?<![\w.@/-])(?:https?://)?(?:www\.)?bilibili\.com/list/watchlater/?"
        r"\?(?:[^&#\s<>\"']*&)*?bvid=(?P<bvid>BV[0-9a-zA-Z]{10})"
        r"(?=$|[&#\s<>\"')\]，。！？])",
    )
    @handle(
        "/BV",
        r"bilibili\.com/(?:(?:video|[a-z]{2}(?:-[A-Za-z0-9]+)?)/)*"
        r"(?P<bvid>BV[0-9a-zA-Z]{10})" + _VIDEO_PAGE_QUERY,
    )
    async def _parse_bv(self, searched: Match[str]):
        """解析视频信息"""
        bvid = str(searched.group("bvid"))
        page_num = int(searched.groupdict().get("page_num") or 1)

        return await self.parse_video(bvid=bvid, page_num=page_num)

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

    @handle(
        "bilibili.com/bangumi/play/",
        r"(?<![\w.@/-])(?:https?://)?(?:www\.)?bilibili\.com/bangumi/play/(?P<kind>ep|ss)(?P<id>\d{1,20})(?![\w])",
    )
    async def _parse_bangumi(self, searched: Match[str]) -> Post:
        """Read a Bilibili season or episode's public introduction.

        Args:
            searched: Matched season or episode URL.

        Returns:
            The introduction, rating, and cover.

        Raises:
            ContentUnavailableError: The season has no public information.
        """
        kind, content_id = searched.group("kind", "id")
        url = f"{WEB_BASE_URL}/bangumi/play/{kind}{content_id}"
        parameter = "ep_id" if kind == "ep" else "season_id"
        async with self.session.get(
            "https://api.bilibili.com/pgc/view/web/season",
            params={parameter: content_id},
            headers={**self.headers, "Referer": url},
            allow_redirects=False,
        ) as response:
            response.raise_for_status()
            payload = await response.json(content_type=None)
        data = (
            payload.get("result")
            if isinstance(payload, dict) and payload.get("code") == 0
            else None
        )
        if not isinstance(data, dict) or not data:
            raise ContentUnavailableError("B 站未返回番剧或影视信息")
        text = [str(data.get("evaluate") or "")]
        rating = data.get("rating")
        if isinstance(rating, dict) and rating.get("score") is not None:
            text.append(f"评分 {rating['score']}")
        latest = data.get("new_ep")
        if isinstance(latest, dict) and latest.get("desc"):
            text.append(str(latest["desc"]))
        if kind == "ep" and isinstance(data.get("episodes"), list):
            for episode in data["episodes"]:
                if isinstance(episode, dict) and str(episode.get("id")) == content_id:
                    if name := episode.get("long_title") or episode.get("title"):
                        text.append(f"当前分集 {name}")
                    break
        cover = data.get("cover")
        if isinstance(cover, str) and cover.startswith("//"):
            cover = f"https:{cover}"
        contents: list[Content] = []
        if description := "\n".join(filter(None, text)):
            contents.append(TextContent(description))
        if isinstance(cover, str) and urlparse(cover).hostname in {
            "i0.hdslb.com",
            "i1.hdslb.com",
            "i2.hdslb.com",
        }:
            contents.append(
                ImageContent(self.downloader.download(cover, default_suffix=".jpg"))
            )
        return Post(
            platform=self.platform,
            url=url,
            title=str(data.get("season_title") or data.get("title") or "B站影视"),
            contents=contents,
        )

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
        # up
        owner = video_info.owner
        author = self._build_author(owner.name, owner.face, owner.mid)
        # 处理分 p
        page_info = video_info.extract_info_with_page(page_num)

        ai_summary = ""
        if video.credential.has_sessdata():
            with suppress(Exception):
                cid = await video.get_cid(page_info.index)
                ai_conclusion = await video.get_ai_conclusion(cid)
                ai_conclusion = convert(ai_conclusion, AIConclusion)
                ai_summary = ai_conclusion.summary

        url = f"{VIDEO_BASE_URL}/{video_info.bvid}"
        url += f"?p={page_info.index + 1}" if page_info.index > 0 else ""

        # Fetch signed playback URLs when the media is requested.
        async def download_video():
            output_path = self.cfg.temp_dir / f"{video_info.bvid}-{page_num}.mp4"
            if output_path.exists():
                return output_path
            if page_info.duration > self.cfg.max_duration:
                raise DurationLimitException
            video_urls, audio_urls = await self.extract_download_urls(
                video=video, page_index=page_info.index
            )
            if not video_urls:
                raise DownloadException("未找到视频下载地址")
            v_url = video_urls[0]
            if not audio_urls:
                source.url = v_url
                return await self.downloader.download(
                    v_url, file_name=output_path.name, backup_urls=video_urls[1:]
                )
            try:
                return await self.downloader.download_av_and_merge(
                    v_url,
                    audio_urls[0],
                    output_path=output_path,
                    video_backups=video_urls[1:],
                    audio_backups=audio_urls[1:],
                    check_total_size=True,
                )
            except DownloadLimitException:
                raise
            except DownloadException:
                logger.warning(
                    f"Bilibili DASH download failed for {video_info.bvid} part "
                    f"{page_info.index + 1}, trying HTML5 MP4"
                )
                playurl = await video.get_download_url(
                    page_index=page_info.index, html5=True
                )
                playurl = playurl.get("video_info") or playurl
                entries = playurl.get("durl") or []
                if len(entries) != 1 or not str(playurl.get("format", "")).startswith(
                    "mp4"
                ):
                    raise DownloadException("B站移动端未返回完整的 MP4 下载地址")
                mp4 = MP4StreamDownloadURL(url=entries[0].get("url") or "")
                candidates = _stream_urls(
                    mp4, entries, bool(getattr(self.mycfg, "block_pcdn", False))
                )
                if not candidates:
                    raise DownloadException("B站移动端未返回 MP4 下载地址")
                path = await self.downloader.download(
                    candidates[0],
                    file_name=output_path.name,
                    backup_urls=candidates[1:],
                )
                source.url = candidates[0]
                return path

        source = MediaSource(download_video)
        dimensions = None
        if (dimension := page_info.dimension) is not None:
            width, height = dimension.width, dimension.height
            if width is not None and height is not None and min(width, height) > 0:
                dimensions = (width, height)
        video_content = VideoContent(
            source,
            cover=self.downloader.download(page_info.cover, default_suffix=".jpg")
            if page_info.cover
            else None,
            duration=page_info.duration,
            description=video_info.desc or "",
            ai_summary=ai_summary,
            title=page_info.part_title or "",
            dimensions=dimensions,
        )

        comments, comment_count, comment_thread = await self._fetch_comments(
            video.get_aid(),
            CommentResourceType.VIDEO,
            video.credential,
            reported_total=video_info.stat.reply,
        )
        return Post(
            platform=self.platform,
            source_id=video_info.bvid,
            url=url,
            title=page_info.title,
            timestamp=page_info.timestamp,
            author=author,
            contents=[video_content],
            view_count=parse_count(video_info.stat.view),
            comments=comments,
            comment_thread=comment_thread,
            comment_count=comment_count
            if comment_count is not None
            else video_info.stat.reply,
            like_count=parse_count(video_info.stat.like),
            favorite_count=parse_count(video_info.stat.favorite),
            share_count=parse_count(video_info.stat.share),
            extra={
                "platform_metrics": {
                    "coin_count": video_info.stat.coin,
                    "danmaku_count": video_info.stat.danmaku,
                },
            },
        )

    def _build_author(self, name: str, avatar_url: str, mid: int) -> Author:
        return Author(
            name,
            avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None,
            source_id=str(mid) if mid > 0 else None,
            profile_url=f"https://space.bilibili.com/{mid}" if mid > 0 else None,
        )

    async def _fetch_comments(
        self,
        oid: int,
        resource_type: CommentResourceType,
        credential: Credential | None = None,
        *,
        reported_total: int | None = None,
    ) -> tuple[list[Comment], int | None, CommentThread | None]:
        if self.cfg.collection.max_comments <= 0:
            return [], None, None

        kind, source_id = str(resource_type.value), str(oid)
        try:
            page = await self._read_comment_page(
                oid, resource_type, credential=credential, reported_total=reported_total
            )
        except Exception as exc:
            logger.warning(
                "Bilibili comments request failed for resource %s (%s)",
                oid,
                type(exc).__name__,
            )
            return [], None, CommentThread(kind, source_id, state="retry_first")
        return (
            list(page.items),
            page.total,
            CommentThread.from_page(kind, source_id, page),
        )

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Read one Bilibili comment page by cursor or page number."""
        try:
            return await self._read_comment_page(
                int(thread.source_id),
                CommentResourceType(int(thread.kind)),
                position=position,
            )
        except ResponseCodeException as exc:
            if exc.code == -101:
                raise LoginRequiredError("Bilibili requires login to continue") from exc
            raise

    async def _read_comment_page(
        self,
        oid: int,
        resource_type: CommentResourceType,
        *,
        credential: Credential | None = None,
        position: PagePosition | None = None,
        reported_total: int | None = None,
    ) -> Page[Comment]:
        numbered_page = position if isinstance(position, int) else None
        async with asyncio.timeout(self.cfg.network.common_timeout):
            credential = credential or await self.login.credential
            if numbered_page is not None:
                payload = await get_comments(
                    oid,
                    resource_type,
                    page_index=numbered_page,
                    order=OrderType.LIKE,
                    credential=credential,
                )
            else:
                payload = await get_comments_lazy(
                    oid,
                    resource_type,
                    order=OrderType.LIKE,
                    credential=credential,
                    **({"offset": position} if position else {}),
                )
        if not isinstance(payload, dict) or not any(
            field in payload
            for field in ("cursor", "page", "replies", "top", "top_replies")
        ):
            raise ParseException("Bilibili did not return comments")
        cursor = payload.get("cursor")
        total = (
            parse_comment_count(cursor.get("all_count"))
            if isinstance(cursor, dict)
            else None
        )
        top = payload.get("top")
        pinned = (top.get("upper"), top.get("admin")) if isinstance(top, dict) else ()
        pinned_ids = {
            str(reply.get("rpid_str") or reply.get("rpid"))
            for reply in pinned
            if isinstance(reply, dict)
        }
        top_replies = payload.get("top_replies")
        replies = payload.get("replies")
        comments: list[Comment] = []
        seen_ids: set[str] = set()
        sticker_sources: dict[str, MediaSource] = {}
        for reply in chain(
            pinned,
            top_replies if isinstance(top_replies, list) else (),
            replies if isinstance(replies, list) else (),
        ):
            if not isinstance(reply, dict):
                continue
            reply_id = reply.get("rpid_str") or reply.get("rpid")
            if not reply_id or str(reply_id) in seen_ids:
                continue
            comment = self._read_comment(
                reply, sticker_sources, pinned=str(reply_id) in pinned_ids
            )
            if comment is None:
                continue
            comments.append(comment)
            seen_ids.add(str(reply_id))
        end_flag = cursor.get("is_end") if isinstance(cursor, dict) else None
        ended = end_flag in (True, "1")
        next_position: PagePosition | None = None
        if numbered_page is not None:
            page = payload.get("page")
            if not isinstance(page, dict):
                raise ParseException("Bilibili did not return comment page metadata")
            actual_page = parse_comment_count(page.get("num"))
            if actual_page != numbered_page and not (
                actual_page == 0 and (replies is None or replies == [])
            ):
                raise ParseException("Bilibili returned a different comment page")
            if isinstance(replies, list) and replies:
                next_position = numbered_page + 1
            ended = next_position is None
        elif not ended:
            for pagination in (
                cursor.get("pagination_reply") if isinstance(cursor, dict) else None,
                payload.get("pagination_reply"),
            ):
                if (
                    isinstance(pagination, dict)
                    and isinstance(offset := pagination.get("next_offset"), str)
                    and offset.strip()
                ):
                    next_position = offset
                    break
        if position is None and next_position is None and end_flag in (False, "0"):
            # Page boundaries may differ, so start the numbered endpoint at page one.
            next_position = 1
        displayed_count = len(comments) + sum(
            len(comment.replies) for comment in comments
        )
        preview_only = (
            position is None
            and next_position is None
            and bool(comments)
            and (not ended or max(total or 0, reported_total or 0) > displayed_count)
        )
        return Page(
            tuple(comments),
            next_position=next_position,
            total=total,
            first_page_only=preview_only,
        )

    def _read_comment(
        self,
        reply: Mapping[str, object],
        sticker_sources: dict[str, MediaSource],
        *,
        pinned: bool = False,
        include_replies: bool = True,
    ) -> Comment | None:
        content = reply.get("content")
        if not isinstance(content, dict):
            return None
        raw_text = content.get("message")
        message = raw_text.strip() if isinstance(raw_text, str) else ""
        pictures = []
        if isinstance(items := content.get("pictures"), list):
            for picture in items:
                if isinstance(picture, dict) and (
                    url := comment_media_url(
                        picture.get("img_src"), _COMMENT_MEDIA_DOMAINS
                    )
                ):
                    pictures.append(
                        self.downloader.download(url, default_suffix=".jpg")
                    )
        if not message and not pictures:
            return None

        sticker_urls = {}
        if isinstance(items := content.get("emote"), dict):
            for token, item in items.items():
                if (
                    token
                    and token in message
                    and isinstance(item, dict)
                    and (
                        url := comment_media_url(
                            item.get("url"), _COMMENT_MEDIA_DOMAINS
                        )
                    )
                ):
                    sticker_urls[token] = url

        replies = ()
        if include_replies and isinstance(items := reply.get("replies"), list):
            replies = tuple(
                child
                for item in items
                if isinstance(item, dict)
                and (
                    child := self._read_comment(
                        item, sticker_sources, include_replies=False
                    )
                )
                is not None
            )
        member = reply.get("member")
        author = member.get("uname") if isinstance(member, dict) else None
        avatar_url = (
            comment_media_url(member.get("avatar"), _COMMENT_MEDIA_DOMAINS)
            if isinstance(member, dict)
            else None
        )
        control = reply.get("reply_control")
        location = control.get("location") if isinstance(control, dict) else None
        up_action = reply.get("up_action")
        reply_count = parse_comment_count(reply.get("count"))
        source_id = parse_comment_id(reply.get("rpid_str") or reply.get("rpid"))
        if replies:
            names = {
                child.source_id: child.author for child in replies if child.source_id
            }
            if source_id is not None and isinstance(author, str):
                names[source_id] = author.strip()
            replies = tuple(
                replace(child, reply_name=names[child.reply_id])
                if child.reply_id in names
                else child
                for child in replies
            )
        return Comment(
            source_id=source_id,
            reply_id=parse_comment_id(reply.get("parent_str") or reply.get("parent")),
            author=(author.strip() or "匿名用户")
            if isinstance(author, str)
            else "匿名用户",
            contents=(
                *catalog_comment_body(
                    message,
                    sticker_urls.keys(),
                    sticker_urls,
                    self.downloader,
                    sticker_sources,
                ),
                *(ImageContent(source) for source in pictures),
            ),
            timestamp=parse_comment_count(reply.get("ctime")),
            like_count=parse_comment_count(reply.get("like")),
            avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None,
            replies=replies,
            reply_count=reply_count
            if reply_count is not None
            else parse_comment_count(reply.get("rcount")),
            location=location.strip() if isinstance(location, str) else "",
            pinned=pinned,
            author_liked=isinstance(up_action, dict) and up_action.get("like") is True,
            author_replied=isinstance(up_action, dict)
            and up_action.get("reply") is True,
        )

    async def parse_dynamic(self, dynamic_id: int) -> Post:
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
        try:
            info = await dynamic.get_info()
        except ApiException as exc:
            text = str(exc)
            if any(code in text for code in ("-412", "-352", "-101")):
                raise ParseException(
                    "B站动态被风控拦截：请在插件设置里填写 B站 Cookie（SESSDATA）后重试"
                ) from exc
            raise ParseException(f"获取 B站动态失败: {exc}") from exc
        dynamic_info = convert(info, DynamicData).item
        result = await self._parse_dynamic_info(dynamic_info)
        parent = result
        seen_ids = {dynamic_info.id_str}
        original = dynamic_info.orig
        while (
            dynamic_info.type == "DYNAMIC_TYPE_FORWARD"
            and isinstance(original, dict)
            and original.get("visible", True)
            and original.get("type") != "DYNAMIC_TYPE_NONE"
        ):
            try:
                dynamic_info = convert({**original, "orig": None}, DynamicInfo)
            except ValidationError:
                break
            if dynamic_info.id_str in seen_ids:
                break
            seen_ids.add(dynamic_info.id_str)
            original_post = await self._parse_dynamic_info(
                dynamic_info, fetch_comments=parent is result
            )
            parent.contents.append(
                PostReferenceContent(original_post, relation="repost")
            )
            parent, original = original_post, original.get("orig")
        return result

    async def _parse_dynamic_info(
        self, dynamic_info: DynamicInfo, *, fetch_comments: bool = True
    ) -> Post:
        """Resolve the content of a single dynamic post.

        Args:
            dynamic_info: Details of the post to render.
            fetch_comments: Whether to request a separate comments page.

        Returns:
            The post with lazy media, metadata, and comments.
        """
        owner = dynamic_info.modules.module_author
        author = self._build_author(owner.name, owner.face, owner.mid)

        contents: list[Content] = []
        comments: list[Comment] = []
        comment_count = None
        video_resolved = False
        text = dynamic_info.text or ""
        major = dynamic_info.modules.major
        if major and major.type == "MAJOR_TYPE_ARCHIVE" and major.archive:
            if bvid := major.archive.bvid:
                try:
                    video = await self.parse_video(bvid=bvid)
                    video.contents = [
                        replace(
                            item,
                            description=item.description or major.archive.desc or "",
                        )
                        if isinstance(item, VideoContent) and not item.description
                        else item
                        for item in (video.contents or ())
                    ]
                    contents.append(PostReferenceContent(video, relation="embed"))
                    body = dynamic_info.modules.module_dynamic
                    text = body.desc.text if body and body.desc else ""
                    video_resolved = True
                except (ApiException, OSError, ValidationError, ParseException) as exc:
                    logger.warning(
                        f"Could not resolve video {bvid} in a dynamic post: {exc}"
                    )

        if not contents:
            images: list[ImageContent | LivePhotoContent] = []
            for image in dynamic_info.images:
                width, height = image.width, image.height
                preview = ImageContent(
                    self.downloader.download(image.url, default_suffix=".jpg"),
                    dimensions=(width, height)
                    if width and height and min(width, height) > 0
                    else None,
                )
                clip = comment_media_url(image.live_url, _LIVE_PHOTO_DOMAINS)
                images.append(
                    live_photo(self.downloader, clip, preview)
                    if clip is not None
                    else preview
                )
            if len(images) > 1:
                contents.append(GalleryContent(tuple(images)))
            else:
                contents.extend(images)

        if text:
            contents.insert(0, TextContent(text))

        stats = dynamic_info.modules.module_stat or {}
        coin_count = self._dynamic_count(stats, "coin")
        comment_count = self._dynamic_count(stats, "comment")
        comment_thread = None
        if not video_resolved and fetch_comments:
            comments, reported_count, comment_thread = await self._fetch_post_comments(
                dynamic_info.basic, reported_total=comment_count
            )
            if reported_count is not None:
                comment_count = reported_count
        return Post(
            platform=self.platform,
            source_id=dynamic_info.id_str,
            url=f"https://t.bilibili.com/{dynamic_info.id_str}",
            title=dynamic_info.title or "",
            timestamp=dynamic_info.timestamp,
            author=author,
            contents=contents,
            comments=comments,
            comment_thread=comment_thread,
            comment_count=comment_count,
            like_count=self._dynamic_count(stats, "like"),
            favorite_count=self._dynamic_count(stats, "favorite"),
            share_count=self._dynamic_count(stats, "forward"),
            extra={"platform_metrics": {"coin_count": coin_count}}
            if coin_count is not None
            else {},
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
        post = await self._parse_opus_obj(await article.turn_to_opus())
        post.url = f"{WEB_BASE_URL}/read/cv{read_id}"
        return post

    async def _parse_opus_obj(self, bili_opus: Opus):
        """解析图文动态信息
        Args:
            opus_id (int): 图文动态 id
        Returns:
            Post: 解析结果
        """
        from .opus import OpusItem, TextNode

        opus_info = await bili_opus.get_info()
        if not isinstance(opus_info, dict):
            raise ParseException("获取图文动态信息失败")
        # 转换为结构体
        opus_data = convert(opus_info, OpusItem)
        logger.debug(f"opus_data: {opus_data}")
        owner = opus_data.author
        author = self._build_author(owner.name, owner.face, owner.mid)
        # 按顺序处理图文内容（参考 parse_read 的逻辑）
        contents: list[Content] = []
        current_text = ""
        for node in opus_data.gen_text_img():
            if isinstance(node, TextNode):
                current_text += node.text
                continue
            if paragraph := current_text.strip():
                contents.append(TextContent(paragraph))
            current_text = ""

            items: list[ImageContent | LivePhotoContent] = []
            for picture in node if isinstance(node, tuple) else (node,):
                width, height = picture.width, picture.height
                dimensions = (
                    (width, height)
                    if width is not None
                    and height is not None
                    and min(width, height) > 0
                    else None
                )
                source = self.downloader.download(picture.url, default_suffix=".jpg")
                clip = comment_media_url(picture.live_url, _LIVE_PHOTO_DOMAINS)
                image = ImageContent(
                    source, dimensions=dimensions, alt=picture.alt or ""
                )
                items.append(
                    live_photo(self.downloader, clip, image)
                    if clip is not None
                    else image
                )
            if isinstance(node, tuple):
                contents.append(GalleryContent(tuple(items)))
            else:
                contents.extend(items)
        if trailing_text := current_text.strip():
            contents.append(TextContent(trailing_text))
        if not contents:
            if notice := opus_data.notice:
                # 如「请跳转至APP内查看完整内容」：平台未下发正文，
                # 不能只发一张只有标题的空卡片，改为把平台提示放进正文。
                contents.append(TextContent(f"B站提示：{notice}，无法解析正文"))
            else:
                raise ContentUnavailableError("B站图文内容为空")
        item = opus_info.get("item")
        basic = item.get("basic") if isinstance(item, dict) else None
        stats = next(
            (stat for module in opus_data.item.modules if (stat := module.module_stat)),
            {},
        )
        coin_count = self._dynamic_count(stats, "coin")
        reported_total = self._dynamic_count(stats, "comment")
        comments, comment_count, comment_thread = await self._fetch_post_comments(
            basic, reported_total=reported_total
        )
        return Post(
            platform=self.platform,
            source_id=opus_data.item.id_str,
            url=f"{WEB_BASE_URL}/opus/{opus_data.item.id_str}",
            title=opus_data.title or "",
            author=author,
            timestamp=opus_data.timestamp,
            contents=contents,
            comments=comments,
            comment_thread=comment_thread,
            comment_count=comment_count
            if comment_count is not None
            else reported_total,
            like_count=self._dynamic_count(stats, "like"),
            favorite_count=self._dynamic_count(stats, "favorite"),
            share_count=self._dynamic_count(stats, "forward"),
            extra={"platform_metrics": {"coin_count": coin_count}}
            if coin_count is not None
            else {},
            # Keep text and images in their parsed order.
        )

    @staticmethod
    def _dynamic_count(stats: Mapping[str, object], key: str) -> int | None:
        counter = stats.get(key)
        return parse_count(counter.get("count")) if isinstance(counter, dict) else None

    async def _fetch_post_comments(
        self, basic: object, *, reported_total: int | None
    ) -> tuple[list[Comment], int | None, CommentThread | None]:
        if isinstance(basic, dict):
            kind = parse_comment_count(basic.get("comment_type"))
            # 新版图文动态（comment_type=17）的评论 oid 是 comment_id_str（即 opus id），
            # rid_str 是旧动态 id，拿去请求评论会被 B 站以 -404 拒绝。
            oid = parse_comment_count(
                basic.get("comment_id_str")
            ) or parse_comment_count(basic.get("rid_str"))
            if oid and kind in (1, 11, 12, 17):
                return await self._fetch_comments(
                    oid, CommentResourceType(kind), reported_total=reported_total
                )
        return [], None, None

    async def parse_live(self, room_id: int):
        """解析直播信息

        Args:
            room_id (int): 直播 id

        Returns:
            Post: 解析结果
        """
        from bilibili_api.live import LiveRoom

        from .live import RoomData

        room = LiveRoom(room_display_id=room_id, credential=await self.login.credential)
        info_dict = await room.get_room_info()

        room_data = convert(info_dict, RoomData)
        info = room_data.room_info
        status = {0: "offline", 1: "live", 2: "offline"}.get(
            info.live_status, "unknown"
        )

        author = Author(
            room_data.name,
            avatar=self.downloader.download(room_data.avatar, default_suffix=".jpg")
            if room_data.avatar
            else None,
        )

        url = f"{WEB_BASE_URL}/blackboard/live/live-activity-player.html?enterTheRoom=0&cid={room_id}"
        return Post(
            platform=self.platform,
            url=url,
            title=room_data.title,
            contents=[
                LiveRoomContent(
                    status=status,
                    categories=tuple(
                        filter(None, (info.parent_area_name, info.area_name))
                    ),
                    tags=tuple(
                        tag for part in info.tags.split(",") if (tag := part.strip())
                    ),
                    cover=ImageContent(
                        self.downloader.download(info.cover, default_suffix=".jpg")
                    )
                    if info.cover
                    else None,
                    keyframe=ImageContent(
                        self.downloader.download(info.keyframe, default_suffix=".jpg")
                    )
                    if info.keyframe
                    else None,
                )
            ],
            author=author,
        )

    async def parse_favlist(self, fav_id: int) -> Post:
        """解析收藏夹信息

        Args:
            fav_id (int): 收藏夹 id

        Returns:
            收藏夹信息及收藏条目
        """
        from bilibili_api.favorite_list import get_video_favorite_list_content

        from .favlist import FavData

        # 只会取一页，20 个
        fav_dict = await get_video_favorite_list_content(fav_id)

        if fav_dict["medias"] is None:
            raise ParseException("收藏夹内容为空, 或被风控")

        favdata = convert(fav_dict, FavData)

        owner = favdata.info.upper
        return Post(
            platform=self.platform,
            source_id=str(fav_id),
            url=f"https://space.bilibili.com/{owner.mid}/favlist?fid={fav_id}",
            title=favdata.title,
            summary=favdata.info.intro,
            timestamp=favdata.timestamp,
            updated_at=favdata.info.mtime or None,
            author=self._build_author(owner.name, owner.face, owner.mid),
            contents=[
                LinkContent(
                    url=fav.url,
                    title=fav.title,
                    description=fav.intro,
                    preview=self.downloader.download(fav.cover, default_suffix=".jpg")
                    if fav.cover
                    else None,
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
    ) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """解析视频下载链接

        Args:
            bvid (str | None): bvid
            avid (int | None): avid
            page_index (int): 页索引 = 页码 - 1
        """

        from bilibili_api.video import (
            AudioStreamDownloadURL,
            VideoDownloadURLDataDetecter,
            VideoStreamDownloadURL,
        )

        if video is None:
            video = await self._get_video(bvid=bvid, avid=avid)

        # 获取下载数据
        download_url_data = await video.get_download_url(page_index=page_index)
        source = download_url_data.get("video_info") or download_url_data
        dash = source.get("dash") or {}
        # Normalize hvc1 streams so bilibili-api can recognize them as HEV.
        for video_data in dash.get("video") or []:
            codecs = video_data.get("codecs", "")
            if isinstance(codecs, str) and codecs.startswith("hvc1"):
                video_data["codecs"] = f"hev,{codecs}"
        detecter = VideoDownloadURLDataDetecter(download_url_data)
        streams = detecter.detect_best_streams(
            video_max_quality=self.video_quality,
            codecs=self.video_codecs,
            no_dolby_video=True,
            no_hdr=True,
        )
        if not streams:
            raise DownloadException("未找到可下载的视频流（可能是所选编码无对应流）")
        video_stream = streams[0]
        filter_pcdn = bool(getattr(self.mycfg, "block_pcdn", False))
        if isinstance(video_stream, MP4StreamDownloadURL):
            return _stream_urls(video_stream, source.get("durl") or [], filter_pcdn), ()
        if not isinstance(video_stream, VideoStreamDownloadURL):
            raise DownloadException("未找到可下载的视频流")
        logger.debug(
            f"视频流质量: {video_stream.video_quality.name}, 编码: {video_stream.video_codecs}"
        )

        video_urls = _stream_urls(video_stream, dash.get("video") or [], filter_pcdn)
        audio_stream = streams[1] if len(streams) > 1 else None
        if not isinstance(audio_stream, AudioStreamDownloadURL):
            return video_urls, ()
        logger.debug(f"音频流质量: {audio_stream.audio_quality.name}")
        audio_entries = list(dash.get("audio") or [])
        flac_audio = (dash.get("flac") or {}).get("audio")
        if flac_audio:
            audio_entries.append(flac_audio)
        audio_entries.extend((dash.get("dolby") or {}).get("audio") or [])
        return video_urls, _stream_urls(audio_stream, audio_entries, filter_pcdn)
