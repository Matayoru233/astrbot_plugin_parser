"""Preview public Steam store applications."""

import json
from collections import OrderedDict
from contextlib import suppress
from functools import partial
from pathlib import Path
from re import Match, fullmatch
from time import monotonic
from typing import ClassVar
from urllib.parse import urlencode, urlsplit

from aiohttp import ClientError
from bs4 import BeautifulSoup

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader, YtDlpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    Content,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ..utils.comments import fetch_comment_json, parse_comment_count, parse_comment_id
from ..utils.url import is_trusted_https_url
from ..utils.webpage import fetch_public_page
from .base import BaseParser, handle


class SteamParser(BaseParser):
    """Search and preview public Steam store games."""

    platform: ClassVar[Platform] = Platform("steam", "Steam")
    STORE_HOST = "store.steampowered.com"
    CDN_DOMAINS = ("steamstatic.com", "steamcdn-a.akamaihd.net")
    STORE_PAGE_SIZE = 50
    SEARCH_CACHE_TTL = 60
    SEARCH_CACHE_SIZE = 32

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(config, proxy=self.proxy)
        self._search_pages: OrderedDict[
            tuple[str, int, int], tuple[float, tuple[Post, ...]]
        ] = OrderedDict()

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search the public Steam catalog for games.

        Args:
            keyword: Text to search for.
            page: One-based result page.
            count: Requested page size, capped at 50.

        Returns:
            Games in Steam's search order, with canonical store URLs.

        Raises:
            ParseException: The store returns an invalid search response.
        """
        keyword = keyword.strip()
        if not keyword or count < 1:
            return []

        size = min(count, self.STORE_PAGE_SIZE)
        start = (max(1, page) - 1) * size
        key = (keyword, start, size)
        cached = self._search_pages.get(key)
        if cached is not None and cached[0] > monotonic():
            return list(cached[1])

        store_url = f"https://{self.STORE_HOST}"
        query = urlencode(
            {
                "term": keyword,
                "category1": 998,  # Games
                "l": "schinese",
                "cc": "cn",
                "infinite": 1,
                "start": start,
                "count": size,
            }
        )
        body, _ = await fetch_public_page(
            self.session, f"{store_url}/search/results/?{query}", (self.STORE_HOST,)
        )
        try:
            payload = json.loads(body)
        except json.JSONDecodeError as exc:
            raise ParseException("Steam 商店返回了无效的搜索结果") from exc
        match payload:
            case {"success": 1, "results_html": str(html), "start": int(offset)}:
                pass
            case _:
                raise ParseException("Steam 商店返回了无效的搜索结果")

        # Steam clamps out-of-range pages to an offset near the end of the list.
        if offset != start:
            return []

        results: dict[str, Post] = {}
        store_rows = BeautifulSoup(html, "html.parser").select("a.search_result_row")
        for row in store_rows:
            href = str(row.get("href", ""))
            app = (
                fullmatch(r"/app/([1-9][0-9]{0,9})(?:/.*)?", urlsplit(href).path)
                if is_trusted_https_url(href, (self.STORE_HOST,))
                else None
            )
            title = row.select_one(".title")
            if (
                app is None
                or app[1] in results
                or title is None
                or not (name := title.get_text(strip=True))
            ):
                continue

            subtitle = " · ".join(
                text
                for selector in (".discount_final_price", ".search_released")
                if (element := row.select_one(selector))
                and (text := element.get_text(" ", strip=True))
            )
            cover = row.select_one(".search_capsule img[src]")
            thumbnail = str(cover["src"]) if cover is not None else ""
            results[app[1]] = Post(
                platform=self.platform,
                contents=None,
                source_id=app[1],
                title=name,
                url=f"{store_url}/app/{app[1]}/",
                summary=subtitle,
                cover=ImageContent(
                    self.downloader.download(thumbnail, default_suffix=".jpg")
                )
                if is_trusted_https_url(thumbnail, self.CDN_DOMAINS)
                else None,
            )

        # Keep the first successful response if requests for the same page overlap.
        now = monotonic()
        cached = self._search_pages.get(key)
        if cached is not None and cached[0] > now:
            return list(cached[1])
        rows = tuple(results.values())
        self._search_pages[key] = (now + self.SEARCH_CACHE_TTL, rows)
        self._search_pages.move_to_end(key)
        if len(self._search_pages) > self.SEARCH_CACHE_SIZE:
            self._search_pages.popitem(last=False)
        return list(rows)

    @handle(
        "store.steampowered.com/app/",
        r"(?<![\w.@/-])https?://store\.steampowered\.com/app/([1-9]\d{0,9})"
        r"(?:/[\w%.-]+)?/?(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_app(self, searched: Match[str]) -> Post:
        """Fetch public store details and defer screenshot and trailer downloads.

        Args:
            searched: The matched Steam store URL.

        Returns:
            The public store preview and deferred media.
        """
        app_id = searched[1]
        url = f"https://{self.STORE_HOST}/app/{app_id}/"
        payload, _ = await fetch_public_page(
            self.session,
            f"https://{self.STORE_HOST}/api/appdetails/?appids={app_id}&l=schinese&cc=cn",
            (self.STORE_HOST,),
        )
        entry = json.loads(payload).get(app_id) or {}
        app = entry.get("data") or {}
        if not entry.get("success") or str(app.get("steam_appid")) != app_id:
            raise ContentUnavailableError("Steam 商店未公开提供该应用的信息")

        header_image = app.get("header_image") or ""
        images = dict.fromkeys(
            [
                header_image,
                *(
                    shot.get("path_full")
                    for shot in app.get("screenshots") or []
                    if isinstance(shot, dict)
                ),
            ]
        )
        contents: list[Content] = []
        cover = None
        for image in images:
            if isinstance(image, str) and is_trusted_https_url(image, self.CDN_DOMAINS):
                component = ImageContent(
                    self.downloader.download(image, default_suffix=".jpg")
                )
                contents.append(component)
                if image == header_image:
                    cover = component
        for movie in app.get("movies") or []:
            if not isinstance(movie, dict):
                continue
            mp4 = movie.get("mp4")
            webm = movie.get("webm")
            mp4 = mp4 if isinstance(mp4, dict) else {}
            webm = webm if isinstance(webm, dict) else {}
            media = next(
                (
                    (candidate, suffix)
                    for candidate, suffix in (
                        (mp4.get("max"), ".mp4"),
                        (mp4.get("480"), ".mp4"),
                        (movie.get("hls_h264"), ".m3u8"),
                        (webm.get("max"), ".webm"),
                        (webm.get("480"), ".webm"),
                    )
                    if isinstance(candidate, str)
                    and is_trusted_https_url(candidate, self.CDN_DOMAINS)
                ),
                None,
            )
            if media is None:
                continue
            trailer_url, suffix = media
            if suffix == ".m3u8":
                # Steam provides a master playlist with separate video and audio.
                source = self.ytdlp.download_video_relaxed(
                    trailer_url, format="bv*[height<=720]+ba/b[height<=720]/b"
                )
                source.url = trailer_url
            else:
                source = self.downloader.download(trailer_url, default_suffix=suffix)
            cover_url = movie.get("thumbnail")
            contents.append(
                VideoContent(
                    source,
                    title=movie.get("name") or "",
                    cover=self.downloader.download(cover_url, default_suffix=".jpg")
                    if isinstance(cover_url, str)
                    and is_trusted_https_url(cover_url, self.CDN_DOMAINS)
                    else None,
                )
            )

        description = BeautifulSoup(
            app.get("short_description") or "", "html.parser"
        ).get_text(" ", strip=True)
        release = (app.get("release_date") or {}).get("date")
        price = (
            "免费"
            if app.get("is_free")
            else (app.get("price_overview") or {}).get("final_formatted")
        )
        details = [
            description,
            f"发行日期 {release}" if release else "",
            f"价格 {price}" if price else "",
        ]
        developers = "、".join(app.get("developers") or [])
        comments = []
        comment_count = None
        recommendations = {}
        limit = self.cfg.collection.max_comments
        if limit > 0:
            scope = {
                "filter": 1,  # Recent
                "languages[0]": "schinese",
                "purchase_type": 0,  # All purchases
            }
            payload = await fetch_comment_json(
                self.session,
                "https://api.steampowered.com/IUserReviewsService/GetAppReviews/v1/",
                params={"appid": app_id, **scope, "num_per_page": min(limit, 100)},
            )
            if isinstance(response := payload.get("response"), dict):
                if isinstance(reviews := response.get("reviews"), list):
                    comments = [
                        review
                        for row in reviews
                        if (review := self._read_review(row)) is not None
                    ]
                if isinstance(summary := response.get("query_summary"), dict):
                    comment_count = parse_comment_count(summary.get("total_reviews"))
                    recommendations = {
                        key: count
                        for key in ("total_positive", "total_negative")
                        if (count := parse_comment_count(summary.get(key))) is not None
                    }
                    if recommendations:
                        recommendations["scope"] = scope
        if description := "\n".join(filter(None, details)):
            contents.insert(0, TextContent(description))
        result = Post(
            platform=self.platform,
            source_id=app_id,
            url=url,
            title=app["name"],
            cover=cover,
            author=Author(
                developers,
                avatar=MediaSource(
                    partial(self._load_developer_avatar, url, header_image)
                ),
            )
            if developers
            else None,
            contents=contents,
            comments=comments,
            comment_count=comment_count,
            extra={"platform_metrics": {"recommendations": recommendations}}
            if recommendations
            else {},
        )
        return result

    async def _load_developer_avatar(self, url: str, header_image: str) -> Path:
        developer_avatar = ""
        game_icon = ""
        with suppress(ClientError, TimeoutError, ParseException):
            page, _ = await fetch_public_page(
                self.session, f"{url}?l=schinese&cc=cn", (self.STORE_HOST,)
            )
            store = BeautifulSoup(page, "html.parser")
            if icon := store.select_one(".apphub_AppIcon img[src]"):
                game_icon = icon.get("src", "")

            for link in store.select("#developers_list a[href]"):
                profile_url = str(link["href"])
                if profile_url.startswith(("/developer/", "/curator/")):
                    profile_url = f"https://{self.STORE_HOST}{profile_url}"
                if not is_trusted_https_url(profile_url, (self.STORE_HOST,)):
                    continue
                if not urlsplit(profile_url).path.startswith(
                    ("/developer/", "/curator/")
                ):
                    continue
                profile, _ = await fetch_public_page(
                    self.session, profile_url, (self.STORE_HOST,)
                )
                if avatar := BeautifulSoup(profile, "html.parser").select_one(
                    "img.curator_avatar[src]"
                ):
                    developer_avatar = avatar.get("src", "")
                break

        for image in dict.fromkeys((developer_avatar, game_icon, header_image)):
            if isinstance(image, str) and is_trusted_https_url(image, self.CDN_DOMAINS):
                with suppress(ClientError, TimeoutError, ParseException):
                    return await self.downloader.download(image, default_suffix=".jpg")
        raise ContentUnavailableError("Steam avatar is unavailable")

    @staticmethod
    def _read_review(row: object) -> Comment | None:
        match row:
            case {"review": str(content)} if text := content.strip():
                pass
            case _:
                return None

        match row.get("voted_up"):
            case True:
                text = f"推荐\n{text}"
            case False:
                text = f"不推荐\n{text}"

        replies = ()
        if isinstance(response := row.get("developer_response"), str) and (
            reply := response.strip()
        ):
            replies = (
                Comment(
                    author="开发者",
                    contents=(TextContent(reply),),
                    timestamp=parse_comment_count(row.get("timestamp_dev_responded")),
                ),
            )
        return Comment(
            source_id=parse_comment_id(row.get("recommendationid")),
            author="Steam 用户",
            language_code={"schinese": "zh-Hans", "tchinese": "zh-Hant"}.get(
                language, ""
            )
            if isinstance(language := row.get("language"), str)
            else "",
            contents=(TextContent(text),),
            timestamp=parse_comment_count(row.get("timestamp_created")),
            like_count=parse_comment_count(row.get("votes_up")),
            reply_count=parse_comment_count(row.get("comment_count")),
            replies=replies,
        )
