"""Preview public Hongguo short dramas and their episodes."""

import json
import re
from base64 import b64decode
from html import unescape
from math import inf
from typing import Any, ClassVar
from urllib.parse import parse_qs, urljoin, urlsplit

from aiohttp import ClientError
from bs4 import BeautifulSoup

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    CommentThread,
    Content,
    ImageContent,
    MarkdownContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ..utils.comments import catalog_comment_body, parse_comment_id
from ..utils.counts import parse_count, parse_rating_value
from ..utils.url import is_trusted_https_url
from ..utils.webpage import fetch_public_page, read_page_body
from .base import BaseParser, handle

_ORIGIN = "https://hongguoduanju.com"
_WEB_HOSTS = ("hongguoduanju.com", "www.hongguoduanju.com")
_SHARE_HOSTS = ("novelquickapp.com", "www.novelquickapp.com")
_MEDIA_DOMAINS = (
    "byteimg.com",
    "douyinpic.com",
    "douyinvod.com",
    "qznovelvod.com",
    "snssdk.com",
)
_IMAGE_DOMAINS = (*_WEB_HOSTS, *_MEDIA_DOMAINS, "fqnovelpic.com")
_REVIEW_STICKER_BASE = (
    "https://lf3-static.bytednsdoc.com/obj/eden-cn/"
    "ukj-slcvu-oadvyn/ljhwZthlaukjlkulzlp/share/emoji/8662"
)
_REVIEW_STICKER_PATTERN = re.compile(r"\[[^\[\]\r\n]{1,24}\]")
# Sticker indices published by the Hongguo web player for app ID 8662.
_REVIEW_STICKER_URLS = {
    f"[{name}]": f"{_REVIEW_STICKER_BASE}/emoji_dr_{index}.png"
    for name, index in {
        "微笑": 1,
        "偷笑": 2,
        "笑": 3,
        "什么": 4,
        "害羞": 5,
        "爱慕": 6,
        "飞吻": 7,
        "奸笑": 8,
        "尬笑": 9,
        "思考": 10,
        "撇嘴": 11,
        "做鬼脸": 12,
        "酷": 13,
        "翻白眼": 14,
        "惊呆": 15,
        "震惊": 16,
        "送心": 17,
        "委屈": 18,
        "快哭了": 19,
        "笑哭": 20,
        "哭": 21,
        "大笑": 22,
        "舔屏": 23,
        "怒": 24,
        "捂脸": 25,
        "吐": 26,
        "恐惧": 27,
        "抓狂": 28,
        "敬礼": 29,
        "石化": 30,
        "OK": 31,
        "赞": 32,
        "爱心": 33,
        "伤心": 34,
        "KISS": 35,
        "懂了": 36,
        "探究": 37,
        "重拳出击": 38,
        "吃瓜": 39,
        "盯": 40,
        "你细品": 41,
        "赶稿中": 42,
        "注意": 43,
        "饱了": 44,
        "码住": 45,
        "学会了": 46,
        "顶帖": 47,
        "求爆更": 48,
        "求关注": 49,
        "爽": 50,
        "鼓掌": 51,
        "没看够": 52,
        "送花": 53,
    }.items()
}
_ID = r"[1-9][0-9]{0,31}"
_VIDEO_ID = rf"(?:{_ID}|v1_[A-Za-z0-9_-]{{1,128}})"
_SHORT = r"/s/[A-Za-z0-9_-]{1,128}"
_LANDING = r"/hongguo/ug/pages/video-(?:animation|detail)-share"
_PLAYER = rf"/player/({_ID})/({_VIDEO_ID})"
_START = r"(?<![A-Za-z0-9_.:/@%?=&#\\-])(?:https?://|//)?(?:www\.)?"
_STOP = r"\s<>\"'`()\[\]{}，。！？；：、（）【】《》「」,!\u3400-\u9fff"
_END = rf"/?(?:[?#][^{_STOP}]*)?(?=$|[{_STOP}]|\.(?=$|\s))"
_ROUTER_STATE = re.compile(r"(?:window\.)?_ROUTER_DATA\s*=\s*(?=\{)")
_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Referer": f"{_ORIGIN}/",
}


def _media_url(value: object, domains: tuple[str, ...]) -> str:
    if not isinstance(value, str) or len(value) > 16_384:
        return ""
    value = value.strip()
    if not value.startswith(("//", "https://", "http://")):
        try:
            value = b64decode(value + "=" * (-len(value) % 4), validate=True).decode()
        except ValueError:
            return ""
    if value.startswith("//"):
        value = f"https:{value}"
    return value if is_trusted_https_url(value, domains) else ""


def _mapping(value: object) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


class HongguoParser(BaseParser):
    """Resolve Hongguo share links and read public series information."""

    platform: ClassVar[Platform] = Platform("hongguo", "红果")

    def __init__(self, config: PluginConfig) -> None:
        super().__init__(config)
        self.downloader = AiohttpDownloader(
            config, headers=_HEADERS, proxy=self.proxy, preserve_url_encoding=True
        )
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "novelquickapp.com", rf"{_START}novelquickapp\.com(?:{_SHORT}|{_LANDING}){_END}"
    )
    @handle(
        "hongguoduanju.com", rf"{_START}hongguoduanju\.com(?:/detail|{_PLAYER}){_END}"
    )
    async def _parse_episode(self, searched: re.Match[str]) -> Post:
        series_id, video_id, app_share = await self._resolve_episode(
            searched[0].rstrip(".")
        )
        detail_url = f"{_ORIGIN}/detail?series_id={series_id}"
        html, _ = await fetch_public_page(
            self.session, detail_url, _WEB_HOSTS, headers=_HEADERS
        )
        detail_page = self._page_data(html, "detail_page")
        detail = detail_page.get("seriesDetail")
        if not isinstance(detail, dict):
            raise ContentUnavailableError("红果官网未返回短剧资料")
        if str(detail.get("series_id", "")) != series_id:
            raise ContentUnavailableError("红果官网返回了其他短剧的资料")

        title = detail.get("series_name")
        videos = detail.get("vid_list")
        if (
            not isinstance(title, str)
            or not title.strip()
            or not isinstance(videos, list)
            or not videos
            or any(
                not isinstance(vid, str) or not re.fullmatch(_VIDEO_ID, vid)
                for vid in videos
            )
            or len(set(videos)) != len(videos)
        ):
            raise ContentUnavailableError("红果官网未返回有效的短剧标题或分集列表")

        unmatched_episode = bool(video_id and video_id not in videos)
        if unmatched_episode and not app_share:
            raise ContentUnavailableError("红果短剧中找不到指定分集")
        if not video_id or unmatched_episode:
            video_id = videos[0]
        episode = videos.index(video_id) + 1
        episode_title = f"{title.strip()} 第{episode}集"
        player_url = f"{_ORIGIN}/player/{series_id}/{video_id}"

        episode_count = detail.get("episode_cnt")
        total = (
            max(episode_count, len(videos))
            if type(episode_count) is int
            else len(videos)
        )
        lines = [f"第{episode}集 / 共{total}集"]
        author = None
        credits = detail.get("celebrities")
        if isinstance(credits, list):
            actors: dict[str, dict[str, Any]] = {}
            for item in credits:
                if (
                    isinstance(item, dict)
                    and isinstance(name := item.get("nickname"), str)
                    and name.strip()
                ):
                    actors.setdefault(name.strip(), item)
            if actors:
                (name, actor), *others = actors.items()
                avatar_url = _media_url(actor.get("avatar"), _IMAGE_DOMAINS)
                actor_id = actor.get("celebrity_id")
                author = Author(
                    name=f"演员：{name}",
                    avatar=self.downloader.download(avatar_url, default_suffix=".jpg")
                    if avatar_url
                    else None,
                    source_id=actor_id if isinstance(actor_id, str) else None,
                )
                if others:
                    lines.append(f"其他演员：{' / '.join(name for name, _ in others)}")
        intro = detail.get("series_intro")
        summary = intro.strip() if isinstance(intro, str) else ""
        if summary:
            lines.append(summary)

        raw_tags = detail.get("tags")
        tags = (
            tuple(
                dict.fromkeys(
                    tag.strip()
                    for tag in raw_tags
                    if isinstance(tag, str) and tag.strip()
                )
            )
            if isinstance(raw_tags, list)
            else ()
        )
        accessible = parse_count(detail.get("accessible_episode_cnt"))
        player = (
            await self._read_player_page(player_url, series_id, video_id)
            if accessible is not None and episode <= accessible
            else {}
        )
        episode_summary = next(
            (
                text.strip()
                for page in (player, detail_page)
                if page.get("episodeSummariesEnabled") is not False
                and isinstance(rows := page.get("episodeSummaries"), list)
                for row in rows
                if isinstance(row, dict)
                and row.get("item_id") == video_id
                and isinstance(text := row.get("summary"), str)
                and text.strip()
            ),
            "",
        )

        series_social = {
            **_mapping(detail_page.get("seriesSocialInfo")),
            **{
                key: value
                for key, value in _mapping(player.get("seriesSocialInfo")).items()
                if value is not None
            },
        }
        episode_social = _mapping(player.get("episodeSocialInfo"))
        episode_comments, episode_comment_count = self._read_reviews(
            episode_social.get("reviews")
        )
        comment_thread = None
        if episode_comments or episode_comment_count:
            comment_thread = CommentThread(
                "episode",
                video_id,
                state="preview_only"
                if episode_comment_count is None
                or episode_comment_count > len(episode_comments)
                else "end",
            )
        extra = self._series_metadata(detail, series_social)
        extra.update(series_id=series_id, episode_number=episode, episode_count=total)
        if accessible is not None:
            extra["accessible_episode_count"] = accessible
        if episode_summary:
            extra["episode_summary"] = episode_summary

        cover_url = _media_url(detail.get("series_cover"), _IMAGE_DOMAINS)
        cover = (
            ImageContent(self.downloader.download(cover_url, default_suffix=".jpg"))
            if cover_url
            else None
        )
        contents: list[Content] = [
            TextContent("\n".join(lines)),
            MarkdownContent(f"在红果官网观看：<{player_url}>"),
        ]
        seo = _mapping(player.get("publicVideoSeo"))
        if seo.get("seriesId") != series_id or seo.get("itemId") != video_id:
            seo = {}
        seconds = seo.get("durationSeconds")
        duration = (
            float(seconds)
            if isinstance(seconds, (float, int))
            and not isinstance(seconds, bool)
            and 0 < seconds < inf
            else None
        )
        video_url = (
            await self._guest_video(player_url, video_id)
            if duration is not None
            and seo.get("available") is True
            and _mapping(player.get("req")).get("pcLoginRequired") is False
            else None
        )
        if video_url and duration is not None:
            poster_url = _media_url(seo.get("posterUrl"), _IMAGE_DOMAINS)
            width = parse_count(seo.get("width"))
            height = parse_count(seo.get("height"))
            contents.append(
                VideoContent(
                    self.downloader.download(
                        video_url,
                        default_suffix=".mp4",
                        headers={**_HEADERS, "Referer": player_url},
                    ),
                    cover=self.downloader.download(poster_url, default_suffix=".jpg")
                    if poster_url
                    else cover.source
                    if cover
                    else None,
                    duration=duration,
                    title=episode_title,
                    dimensions=(width, height) if width and height else None,
                    description=episode_summary,
                )
            )
        else:
            if episode_summary:
                contents.insert(1, TextContent(f"本集简介：{episode_summary}"))
            if cover:
                contents.append(cover)

        published = str(detail.get("first_visible_time", ""))
        return Post(
            self.platform,
            source_id=video_id,
            url=player_url,
            title=episode_title,
            summary=summary,
            cover=cover,
            author=author,
            duration=round(duration) if duration is not None else None,
            timestamp=int(published)
            if re.fullmatch(r"[1-9][0-9]{0,9}", published)
            else None,
            tags=tags,
            like_count=parse_count(episode_social.get("episode_like_count")),
            favorite_count=parse_count(series_social.get("series_favorite_count")),
            comment_count=episode_comment_count,
            comments=episode_comments,
            comment_thread=comment_thread,
            contents=contents,
            extra=extra,
        )

    async def _resolve_episode(self, url: str) -> tuple[str, str, bool]:
        """Resolve the series, optional episode, and App share status."""
        url = unescape(url)
        if url.startswith(("https://", "http://")):
            url = url.split("://", 1)[1]
        current = "https://" + url.removeprefix("//")
        for _ in range(6):
            if not is_trusted_https_url(current, (*_WEB_HOSTS, *_SHARE_HOSTS)):
                break
            parsed = urlsplit(current)
            path = parsed.path.rstrip("/")
            if parsed.hostname in _SHARE_HOSTS and re.fullmatch(_SHORT, path):
                short_url = f"https://{parsed.hostname}{path}/"
                async with self.session.get(
                    short_url, headers=_HEADERS, allow_redirects=False
                ) as response:
                    location = response.headers.get("Location")
                    if response.status not in {301, 302, 303, 307, 308} or not location:
                        raise ContentUnavailableError("红果短链未返回有效跳转")
                    try:
                        current = urljoin(short_url, location)
                    except ValueError:
                        break
                continue
            if parsed.hostname in _WEB_HOSTS and (
                player := re.fullmatch(_PLAYER, path)
            ):
                return player[1], player[2], False

            try:
                query = parse_qs(
                    parsed.query, keep_blank_values=True, max_num_fields=64
                )
            except ValueError:
                break
            if parsed.hostname in _WEB_HOSTS and path == "/detail":
                series = query.get("series_id", [])
                if len(series) == 1 and re.fullmatch(_ID, series[0]):
                    return series[0], "", False
            if parsed.hostname in _SHARE_HOSTS and re.fullmatch(_LANDING, path):
                series, videos = query.get("video_id", []), query.get("vid", [])
                if (
                    len(series) == 1
                    and re.fullmatch(_ID, series[0])
                    and (
                        not videos
                        or len(videos) == 1
                        and re.fullmatch(_VIDEO_ID, videos[0])
                    )
                ):
                    return series[0], videos[0] if videos else "", True
            break
        raise ContentUnavailableError("红果链接无效或未指向支持的短剧页面")

    def _series_metadata(
        self, detail: dict[str, Any], social: dict[str, Any]
    ) -> dict[str, Any]:
        extra: dict[str, Any] = {}
        for key, value in (
            ("record_number", detail.get("record_number")),
            (
                "series_group_id",
                _mapping(detail.get("season_info")).get("series_group_id"),
            ),
        ):
            if isinstance(value, str) and value.strip():
                extra[key] = value.strip()
        if (like_count := parse_count(social.get("series_like_count"))) is not None:
            extra["series_like_count"] = like_count
        series_reviews, review_count = self._read_reviews(social.get("reviews"))
        if series_reviews or review_count is not None:
            extra["series_reviews"] = {
                "items": series_reviews,
                "total_count": review_count,
            }

        heat = _mapping(social.get("hot_score_data"))
        heat_label = heat.get("text")
        rating_fields = {
            "value": parse_rating_value(social.get("rating")),
            "vote_count": parse_count(social.get("rating_count")),
        }
        heat_fields = {
            "value": parse_count(heat.get("score")),
            "label": heat_label.strip()
            if isinstance(heat_label, str) and heat_label.strip()
            else None,
        }
        metrics: dict[str, dict[str, object]] = {}
        for name, fields in (("rating", rating_fields), ("heat", heat_fields)):
            known = {key: value for key, value in fields.items() if value is not None}
            if known:
                metrics[name] = known
        if metrics:
            extra["platform_metrics"] = metrics
        return extra

    def _read_reviews(self, value: object) -> tuple[list[Comment], int | None]:
        reviews = _mapping(value)
        rows = reviews.get("reviews")
        comments: list[Comment] = []
        sticker_sources: dict[str, MediaSource] = {}
        if isinstance(rows, list):
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or not isinstance(text := row.get("content"), str)
                    or not text.strip()
                ):
                    continue
                name = row.get("user_name")
                avatar_url = _media_url(row.get("user_avatar"), _IMAGE_DOMAINS)
                body = catalog_comment_body(
                    text.strip(),
                    set(_REVIEW_STICKER_PATTERN.findall(text)),
                    _REVIEW_STICKER_URLS,
                    self.downloader,
                    sticker_sources,
                )
                comments.append(
                    Comment(
                        author=name.strip()
                        if isinstance(name, str) and name.strip()
                        else "匿名用户",
                        avatar=self.downloader.download(
                            avatar_url, default_suffix=".jpg"
                        )
                        if avatar_url
                        else None,
                        contents=body,
                        source_id=parse_comment_id(row.get("review_id")),
                        timestamp=parse_count(row.get("create_time")),
                        like_count=parse_count(row.get("digg_count")),
                    )
                )
        return comments, parse_count(reviews.get("total_count"))

    async def _read_player_page(
        self, player_url: str, series_id: str, video_id: str
    ) -> dict[str, Any]:
        headers = {**_HEADERS, "Referer": player_url}
        try:
            html, _ = await fetch_public_page(
                self.session, player_url, _WEB_HOSTS, headers=headers
            )
            page = self._page_data(html, "player_(series_id)/(vid)/page")
            return (
                page
                if page.get("series_id") == series_id and page.get("vid") == video_id
                else {}
            )
        except (ClientError, ParseException, TimeoutError, ValueError, RecursionError):
            return {}

    async def _guest_video(self, player_url: str, video_id: str) -> str | None:
        headers = {**_HEADERS, "Referer": player_url}
        try:
            async with self.session.post(
                f"{_ORIGIN}/api/video/protected/fallback-play-info?aid=8662",
                json={"item_id": video_id},
                headers={**headers, "X-XS-From-Web": "1"},
                allow_redirects=False,
            ) as response:
                if response.status != 200:
                    return None
                payload = json.loads(await read_page_body(response))
            if not isinstance(payload, dict):
                return None
            status = payload.get("base_resp")
            code = status.get("StatusCode") if isinstance(status, dict) else None
            if type(code) is not int or code != 0:
                return None
            url = _media_url(payload.get("main_url"), _MEDIA_DOMAINS)
            if url:
                query = parse_qs(
                    urlsplit(url).query, keep_blank_values=True, max_num_fields=128
                )
                if not query.keys() & {"start", "end"}:
                    return url
        except (ClientError, ParseException, TimeoutError, ValueError, RecursionError):
            return None
        return None

    @staticmethod
    def _page_data(html: str, key: str) -> dict[str, Any]:
        decoder = json.JSONDecoder()
        for script in BeautifulSoup(html, "html.parser").find_all("script", src=False):
            source = (script.string or "").strip()
            if script.get("id") != "__MODERN_ROUTER_DATA__":
                marker = _ROUTER_STATE.search(source)
                if not marker:
                    continue
                source = source[marker.end() :]
            try:
                state, _ = decoder.raw_decode(source)
                page = state["loaderData"][key]
                if isinstance(page, dict) and page.get("isSuccess") is not False:
                    return page
            except (KeyError, TypeError, ValueError, RecursionError):
                continue
        raise ContentUnavailableError("红果官网未返回有效页面数据")
