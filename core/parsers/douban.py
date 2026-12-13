"""Preview public Douban subjects and group topics."""

import json
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from re import Match, fullmatch
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, VerificationRequiredError
from ..models import (
    Author,
    Comment,
    ImageContent,
    ParseResult,
    Platform,
    SendGroup,
    TextContent,
)
from ..utils.article import article_contents
from ..utils.comments import comment_media_url, fetch_comment_json, parse_comment_count
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, fetch_public_page, read_page_body
from .base import BaseParser, handle


class DoubanParser(BaseParser):
    """Show movie and book details or the opening post of a group topic."""

    platform: ClassVar[Platform] = Platform("douban", "豆瓣")
    DOMAINS = ("movie.douban.com", "book.douban.com", "m.douban.com", "sec.douban.com")
    TOPIC_DOMAINS = ("douban.com",)
    IMAGE_DOMAINS = ("doubanio.com", "douban.com")
    TOPIC_PATH = r"/group/topic/(?P<id>[1-9][0-9]{0,18})/?"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "douban.com/",
        r"(?<![\w.@/-])https?://(?:(?P<desktop>movie|book)\.douban\.com/|"
        r"m\.douban\.com/(?P<mobile>movie|book)/)subject/([1-9]\d{0,18})/?"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_subject(self, searched: Match[str]) -> ParseResult:
        """Fetch a public movie or book subject and read its visible fields.

        Args:
            searched: The matched desktop or mobile subject URL.

        Returns:
            The public subject overview and available cover.
        """
        desktop, mobile, subject_id = searched.groups()
        kind = desktop or mobile
        host = f"{kind}.douban.com"
        path = f"/subject/{subject_id}"
        url = f"https://{host}{path}/"
        mobile_path = f"/{kind}{path}"
        html, final_url = await fetch_public_page(
            self.session,
            f"https://m.douban.com{mobile_path}/",
            self.DOMAINS,
            headers=MOBILE_PAGE_HEADERS,
        )
        final = urlsplit(final_url)
        if final.hostname == "sec.douban.com":
            raise VerificationRequiredError("豆瓣要求在官方页面完成访问验证")
        if (final.hostname, final.path.rstrip("/")) not in {
            (host, path),
            ("m.douban.com", mobile_path),
        }:
            raise ContentUnavailableError("豆瓣链接未指向同一个条目")
        page = BeautifulSoup(html, "html.parser")
        title = page.select_one("h1, .sub-title")
        info = page.select_one("#info")
        mobile_info = page.select_one(".sub-info")
        if title is None or (info is None and mobile_info is None):
            raise ContentUnavailableError("豆瓣条目信息不可访问")
        synopsis = page.select_one("#link-report .all") or page.select_one(
            '[property="v:summary"], #link-report .intro, #link-report .short, '
            ".subject-intro .bd p, .subject-section_intro .section-intro_desc"
        )
        rating = page.select_one('meta[itemprop="ratingValue"]') or page.select_one(
            ".rating_num"
        )
        author = (
            info.select_one('[rel="v:directedBy"]' if kind == "movie" else "a")
            if info
            else None
        )
        cover = page.select_one('meta[property="og:image"]')
        source = cover.get("content") if cover else None
        if not source and (poster := page.select_one("#mainpic img")):
            source = poster.get("src")
        image = urljoin(final_url, source) if isinstance(source, str) else ""
        details: list[str] = []
        if info:
            for line_break in info.find_all("br"):
                line_break.replace_with("\n")
            details.extend(
                " ".join(line.split())
                for line in info.get_text().splitlines()
                if line.strip()
            )
        elif mobile_info:
            details.extend(
                " ".join(node.get_text(" ", strip=True).split())
                for node in mobile_info.select(".sub-original-title, .sub-meta")
            )
        if rating:
            score = rating.get("content") or rating.get_text(strip=True)
            if isinstance(score, str) and score not in {"", "0", "0.0"}:
                details.append(f"豆瓣评分 {score}")
        if synopsis:
            details.extend(("", synopsis.get_text("\n", strip=True)))
        elif (
            meta := page.select_one('meta[property="og:description"]')
        ) and isinstance(value := meta.get("content"), str):
            details.append(value)
        result = self.result(
            url=url,
            title=title.get_text(" ", strip=True),
            author=Author(author.get_text(strip=True)) if author else None,
            text="\n".join(details),
            contents=[
                ImageContent(
                    self.downloader.download(
                        image, default_suffix=".jpg", headers={"Referer": url}
                    )
                )
            ]
            if is_trusted_https_url(image, self.IMAGE_DOMAINS)
            else [],
        )
        if result.contents and not self.cfg.send.render_card:
            summary = "\n".join(part for part in (result.header, result.text) if part)
            result.send_groups = [
                SendGroup(contents=[TextContent(summary), *result.contents])
            ]
        return result

    @handle(
        "douban.com/group/topic/",
        rf"(?<![\w.@/-])https?://(?:(?:www|m)\.)?douban\.com{TOPIC_PATH}"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_topic(self, searched: Match[str]) -> ParseResult:
        """Read the opening post and preserve the order of text and images."""
        topic_id = searched["id"]
        url = f"https://www.douban.com/group/topic/{topic_id}/"
        api_url = f"https://m.douban.com/rexxar/api/v2/group/topic/{topic_id}"
        async with self.session.get(
            api_url, headers=MOBILE_PAGE_HEADERS, allow_redirects=False
        ) as response:
            if response.status != 200:
                raise ContentUnavailableError("豆瓣小组帖子暂不可访问")
            try:
                topic = json.loads(await read_page_body(response))
            except (ValueError, RecursionError) as exc:
                raise ContentUnavailableError("豆瓣小组帖子数据无效") from exc

        if (
            not isinstance(topic, dict)
            or str(topic.get("id")) != topic_id
            or not isinstance(title := topic.get("title"), str)
            or not title.strip()
        ):
            raise ContentUnavailableError("豆瓣未返回对应的小组帖子")

        share_url = topic.get("url")
        if (
            isinstance(share_url, str)
            and is_trusted_https_url(share_url, self.TOPIC_DOMAINS)
            and (route := fullmatch(self.TOPIC_PATH, urlsplit(share_url).path))
            and route["id"] == topic_id
        ):
            url = share_url
        headers = {"Referer": url}

        body = topic.get("content")
        contents = article_contents(
            body if isinstance(body, str) else "",
            url,
            self.IMAGE_DOMAINS,
            self.downloader,
        )
        photos = topic.get("photos")
        if topic.get("image_layout") == "horizontal" and isinstance(photos, list):
            seen = {item.url for item in contents if isinstance(item, ImageContent)}
            for photo in photos:
                match photo:
                    case {"image": {"large": {"url": str(image)}}} if (
                        image not in seen
                        and is_trusted_https_url(image, self.IMAGE_DOMAINS)
                    ):
                        contents.append(
                            ImageContent(
                                self.downloader.download(
                                    image, default_suffix=".jpg", headers=headers
                                )
                            )
                        )
                        seen.add(image)

        author = None
        match topic.get("author"):
            case {"name": str(name)} as profile if name.strip():
                avatar = profile.get("avatar")
                author = Author(
                    name,
                    avatar=self.downloader.download(
                        avatar, default_suffix=".jpg", headers=headers
                    )
                    if isinstance(avatar, str)
                    and is_trusted_https_url(avatar, self.IMAGE_DOMAINS)
                    else None,
                )

        timestamp = None
        if isinstance(created := topic.get("create_time"), str):
            with suppress(ValueError):
                published = datetime.fromisoformat(created)
                if published.tzinfo is None:
                    published = published.replace(tzinfo=timezone(timedelta(hours=8)))
                timestamp = int(published.timestamp())

        comments = []
        total = parse_comment_count(topic.get("comments_count"))
        limit = self.cfg.rules.max_comments or 0
        if limit > 0:
            response = await fetch_comment_json(
                self.session,
                f"{api_url}/comments",
                params={"count": str(limit)},
                headers=MOBILE_PAGE_HEADERS,
            )
            reported = parse_comment_count(response.get("total"))
            if reported is not None:
                total = reported
            seen_comments = set()
            for section in ("popular_comments", "comments"):
                rows = response.get(section)
                if not isinstance(rows, list):
                    continue
                for row in rows:
                    match row:
                        case {
                            "id": str(comment_id),
                            "text": str(text),
                            "author": dict(user),
                        } if comment_id not in seen_comments:
                            seen_comments.add(comment_id)
                        case _:
                            continue
                    avatar_url = comment_media_url(
                        user.get("avatar"), self.IMAGE_DOMAINS
                    )
                    pictures = []
                    if isinstance(photos := row.get("photos"), list):
                        for photo in photos:
                            match photo:
                                case {"image": {"large": {"url": str(source)}}} if (
                                    image_url := comment_media_url(
                                        source, self.IMAGE_DOMAINS
                                    )
                                ):
                                    pictures.append(
                                        self.downloader.download(
                                            image_url,
                                            default_suffix=".jpg",
                                            headers=headers,
                                        )
                                    )
                    if not text.strip() and not pictures:
                        continue
                    created_at = None
                    if isinstance(created := row.get("create_time"), str):
                        with suppress(ValueError, OSError, OverflowError):
                            published = datetime.fromisoformat(created)
                            if published.tzinfo is None:
                                published = published.replace(
                                    tzinfo=timezone(timedelta(hours=8))
                                )
                            created_at = int(published.timestamp())
                    ref = row.get("ref_comment")
                    ref_author = ref.get("author") if isinstance(ref, dict) else None
                    comments.append(
                        Comment(
                            author=str(user.get("name") or ""),
                            text=text.strip(),
                            pictures=tuple(pictures),
                            avatar=self.downloader.download(
                                avatar_url, default_suffix=".jpg", headers=headers
                            )
                            if avatar_url
                            else None,
                            timestamp=created_at,
                            like_count=parse_comment_count(row.get("vote_count")),
                            location=str(row.get("ip_location") or ""),
                            reply_to=str(ref_author.get("name") or "")
                            if isinstance(ref_author, dict)
                            else "",
                        )
                    )
                    if len(comments) >= limit:
                        break
                if len(comments) >= limit:
                    break
        result = self.result(
            url=url,
            title=title,
            author=author,
            timestamp=timestamp,
            text="\n".join(
                item.text for item in contents if isinstance(item, TextContent)
            ),
            contents=contents,
            comments=comments,
            comment_count=total,
        )
        if not self.cfg.send.render_card:
            result.send_groups = [
                SendGroup(contents=[TextContent(result.header or title), *contents])
            ]
        return result
