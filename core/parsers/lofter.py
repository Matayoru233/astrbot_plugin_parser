import json
from re import Match, fullmatch
from typing import Any, ClassVar
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError, ParseException
from ..models import (
    Author,
    Comment,
    Content,
    GalleryContent,
    ImageContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ..utils.article import article_contents
from ..utils.comments import (
    catalog_comment_body,
    comment_media_url,
    fetch_comment_json,
    parse_comment_id,
)
from ..utils.counts import parse_count
from ..utils.redirect import resolve_redirect
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, read_page_body
from .base import BaseParser, handle

_BLOG_NAME = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_POST_URL = (
    rf"(?:https?://)?(?P<host>(?:{_BLOG_NAME}\.)?lofter\.com)"
    r"/post/(?P<blog>[0-9a-fA-F]{1,16})_(?P<post>[0-9a-fA-F]{1,16})/?"
)
_SHORT_PATH = r"/-s/[A-Za-z0-9]+/?"
_URL_START = r"(?<![A-Za-z0-9_.@/\\-])"
_URL_END = r"(?=$|[\s?#<>\"'()\[\]{},，。！？、；）】》])"
_MEDIA_HOSTS = ("avaimg.lf127.net", *(f"imglf{i}.lf127.net" for i in range(10)))
_VIDEO_HOST = "vodm2lzexwq.vod.126.net"


class LofterParser(BaseParser):
    """Parse public LOFTER text, photo, and video posts."""

    platform: ClassVar[Platform] = Platform("lofter", "老福特")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.downloader = AiohttpDownloader(
            config,
            proxy=self.proxy,
            trusted_hosts=(*_MEDIA_HOSTS, _VIDEO_HOST),
            preserve_url_encoding=True,
        )
        self._resources.push_async_callback(self.downloader.close)

    async def search(
        self, keyword: str, *, page: int = 1, count: int = 10
    ) -> list[Post]:
        """Search public LOFTER posts by tag.

        Args:
            keyword: Tag to search for, optionally written with hash marks.
            page: One-based result page.
            count: Number of candidates to seek in complete platform batches.

        Returns:
            Distinct candidates in the order returned by LOFTER.

        Raises:
            ParseException: The search endpoint was unavailable or returned invalid data.
        """
        tag = keyword.strip()
        if tag.startswith("#"):
            tag = tag[1:].removesuffix("#").strip()
        if not tag or count <= 0:
            return []

        offset = 0
        seen: set[str] = set()
        target_page = max(1, page)
        page_results: list[Post] = []

        # Replaying the preceding result pages makes the next request follow
        # the platform cursor actually consumed by those pages. This matters
        # when a fixed-size batch contains invalid rows or duplicate posts.
        for current_page in range(1, target_page + 1):
            page_results = []
            while len(page_results) < count:
                async with self.session.post(
                    "https://api.lofter.com/newapi/tagPosts.json",
                    data={
                        "product": "lofter-android-8.1.20",
                        "tag": tag,
                        "type": "total",
                        "offset": str(offset),
                    },
                    headers=MOBILE_PAGE_HEADERS,
                    allow_redirects=False,
                ) as response:
                    if response.status != 200:
                        raise ContentUnavailableError("老福特标签搜索暂不可用")
                    try:
                        payload = json.loads(await read_page_body(response))
                    except (ValueError, RecursionError) as exc:
                        raise ParseException("老福特搜索响应格式无效") from exc

                if not isinstance(payload, dict) or parse_count(payload.get("code")) != 0:
                    raise ContentUnavailableError("老福特标签搜索暂不可用")
                data = payload.get("data")
                if data is None:
                    break
                if not isinstance(data, dict) or not isinstance(data.get("list"), list):
                    raise ParseException("老福特搜索结果格式无效")
                rows = data["list"]
                if not rows:
                    break
                for row in rows:
                    candidate = self._search_candidate(row)
                    if candidate is not None and candidate.url not in seen:
                        # The permalink path contains both blog and post IDs;
                        # keying by URL avoids collapsing identical post IDs
                        # from different blogs.
                        seen.add(candidate.url)
                        page_results.append(candidate)

                next_offset = parse_count(data.get("offset"))
                if next_offset is None or next_offset <= offset:
                    break
                offset = next_offset

                if len(page_results) >= count:
                    break

            if current_page == target_page:
                return page_results
            if not page_results:
                return []
        return page_results

    def _search_candidate(self, row: object) -> Post | None:
        match row:
            case {
                "blogInfo": {"blogName": str(blog_name)} as blog,
                "postData": {"postView": {"permalink": str(permalink)} as view} as data,
            }:
                pass
            case _:
                return None
        profile_url = f"https://{blog_name}.lofter.com"
        matched = fullmatch(_POST_URL, f"{profile_url}/post/{permalink}")
        if matched is None or not fullmatch(_BLOG_NAME, blog_name):
            return None

        blog_id = int(matched["blog"], 16)
        post_id = int(matched["post"], 16)
        url = f"{profile_url}/post/{blog_id:x}_{post_id:x}"
        title = view.get("title")
        title = title.strip() if isinstance(title, str) else ""
        digest = view.get("digest")
        summary = (
            BeautifulSoup(digest, "html.parser").get_text(" ", strip=True)
            if isinstance(digest, str)
            else ""
        )
        first_image = view.get("firstImage")
        cover = (
            comment_media_url(first_image.get("orign"), _MEDIA_HOSTS)
            if isinstance(first_image, dict)
            else None
        )
        nickname = blog.get("blogNickName")
        avatar = comment_media_url(blog.get("bigAvaImg"), _MEDIA_HOSTS)
        stats = data.get("postCount")
        stats = stats if isinstance(stats, dict) else {}
        published = parse_count(view.get("publishTime"))
        return Post(
            self.platform,
            contents=None,
            source_id=str(post_id),
            url=url,
            title=title or summary or f"老福特帖子 {post_id}",
            summary=summary if title and title != summary else "",
            cover=ImageContent(self._image_source(cover, url)) if cover else None,
            author=Author(
                nickname if isinstance(nickname, str) and nickname else blog_name,
                avatar=self._image_source(avatar, url) if avatar else None,
                source_id=str(blog_id),
                profile_url=profile_url,
            ),
            timestamp=published // 1000 if published is not None else None,
            view_count=parse_count(stats.get("viewCount")),
            like_count=parse_count(stats.get("favoriteCount")),
            share_count=parse_count(stats.get("shareCount")),
            comment_count=parse_count(stats.get("responseCount")),
        )

    @handle(
        "s.lofter.com/",
        rf"{_URL_START}(?:https?://)?s\.lofter\.com(?P<path>{_SHORT_PATH}){_URL_END}",
    )
    async def _parse_short(self, searched: Match[str]) -> Post:
        url = f"https://s.lofter.com{searched['path']}"
        for _ in range(5):
            target = await resolve_redirect(
                self.session,
                url,
                headers=MOBILE_PAGE_HEADERS,
                proxy=self.proxy,
                retries=self.cfg.network.download_retry_times,
            )
            try:
                target = urljoin(url, target)
            except ValueError:
                break
            if not is_trusted_https_url(target, ("lofter.com",)):
                break
            parts = urlsplit(target)
            if post := fullmatch(_POST_URL, f"https://{parts.hostname}{parts.path}"):
                return await self._parse_post(post)
            if (
                parts.hostname != "s.lofter.com"
                or not fullmatch(_SHORT_PATH, parts.path)
                or target == url
            ):
                break
            url = target
        raise ContentUnavailableError("老福特短链未指向公开帖子")

    @handle("lofter.com/", rf"{_URL_START}{_POST_URL}{_URL_END}")
    async def _parse_post(self, searched: Match[str]) -> Post:
        blog_id = int(searched["blog"], 16)
        post_id = int(searched["post"], 16)
        try:
            async with self.session.post(
                "https://api.lofter.com/oldapi/post/detail.api",
                params={"product": "lofter-android-8.1.20"},
                data={"postid": str(post_id), "targetblogid": str(blog_id)},
                headers=MOBILE_PAGE_HEADERS,
                allow_redirects=False,
            ) as response:
                if response.status in {403, 404, 410}:
                    raise ContentUnavailableError("老福特帖子不存在或无法公开访问")
                response.raise_for_status()
                if response.status != 200:
                    raise ContentUnavailableError("老福特帖子不可访问")
                payload = json.loads(await read_page_body(response))
        except (ValueError, RecursionError) as exc:
            raise ParseException("老福特帖子响应格式无效") from exc

        meta = payload.get("meta") if isinstance(payload, dict) else None
        if not isinstance(meta, dict) or parse_count(meta.get("status")) != 200:
            raise ContentUnavailableError("老福特帖子不存在或无法公开访问")
        detail = payload.get("response")
        rows = detail.get("posts") if isinstance(detail, dict) else None
        entry = rows[0] if isinstance(rows, list) and rows else None
        post = entry.get("post") if isinstance(entry, dict) else None
        if (
            not isinstance(post, dict)
            or parse_count(post.get("id")) not in (None, post_id)
            or parse_count(post.get("blogId")) not in (None, blog_id)
        ):
            raise ContentUnavailableError("老福特未返回对应的帖子")

        blog = post.get("blogInfo")
        blog = blog if isinstance(blog, dict) else {}
        name = blog.get("blogName")
        host = (
            f"{name}.lofter.com"
            if isinstance(name, str) and fullmatch(_BLOG_NAME, name)
            else searched["host"]
        )
        profile_url = f"https://{host}"
        url = f"{profile_url}/post/{blog_id:x}_{post_id:x}"
        contents = self._post_contents(post, url)
        video = self._video_content(post.get("embed"), url)
        if video is not None:
            contents.append(video)
        title = post.get("title")
        title = title.strip() if isinstance(title, str) else ""
        if not (title or contents):
            raise ContentUnavailableError("老福特帖子正文为空")

        nickname = blog.get("blogNickName")
        avatar = comment_media_url(blog.get("bigAvaImg"), _MEDIA_HOSTS)
        stats = post.get("postCount")
        stats = stats if isinstance(stats, dict) else {}
        published = parse_count(post.get("publishTime"))
        tags = post.get("tagList")
        return Post(
            self.platform,
            source_id=str(post_id),
            url=url,
            title=title,
            author=Author(
                nickname
                if isinstance(nickname, str) and nickname
                else host.split(".")[0],
                avatar=self._image_source(avatar, url) if avatar else None,
                source_id=str(blog_id),
                profile_url=profile_url,
            ),
            timestamp=published // 1000 if published is not None else None,
            tags=tuple(tag for tag in tags if isinstance(tag, str) and tag)
            if isinstance(tags, list)
            else (),
            contents=contents,
            duration=video.duration if video and video.duration else None,
            like_count=parse_count(stats.get("favoriteCount")),
            share_count=parse_count(stats.get("shareCount")),
            comment_count=parse_count(stats.get("responseCount")),
            comments=await self._fetch_comments(blog_id, post_id, url)
            if self.cfg.collection.max_comments > 0
            else [],
        )

    def _post_contents(self, post: dict[str, Any], url: str) -> list[Content]:
        photos = post.get("photoLinks")
        if isinstance(photos, str):
            try:
                photos = json.loads(photos)
            except (ValueError, RecursionError):
                photos = None

        originals: dict[str, str] = {}
        aliases: dict[str, str] = {}
        if isinstance(photos, list):
            for photo in photos:
                if not isinstance(photo, dict):
                    continue
                variants = [
                    image
                    for key in ("orignWithTag", "orign", "middle", "small")
                    if (image := comment_media_url(photo.get(key), _MEDIA_HOSTS))
                ]
                if variants:
                    original = originals.setdefault(
                        variants[0].split("?", 1)[0], variants[0]
                    )
                    for image in variants:
                        aliases[image.split("?", 1)[0]] = original

        html = post.get("content") or post.get("caption")
        body = BeautifulSoup(html if isinstance(html, str) else "", "html.parser")
        for image in body.select("img"):
            src = (
                image.get("data-src") or image.get("data-original") or image.get("src")
            )
            if (src := comment_media_url(src, _MEDIA_HOSTS)) and (
                original := aliases.get(src.split("?", 1)[0])
            ):
                image["data-src"] = original

        contents = article_contents(
            body, url, _MEDIA_HOSTS, self.downloader, markdown=True, preserve_links=True
        )
        seen = {
            item.source.url.split("?", 1)[0]
            for item in contents
            if isinstance(item, ImageContent)
        }
        attachments = tuple(
            ImageContent(self._image_source(photo, url))
            for key, photo in originals.items()
            if key not in seen
        )
        if len(attachments) == 1:
            contents.append(attachments[0])
        elif attachments:
            contents.append(GalleryContent(attachments))
        return contents

    def _video_content(self, embed: object, url: str) -> VideoContent | None:
        if isinstance(embed, str):
            try:
                embed = json.loads(embed)
            except (ValueError, RecursionError):
                return None
        if not isinstance(embed, dict) or embed.get("type") != "uservideo":
            return None

        for key in ("originUrl", "flashurl"):
            source = embed.get(key)
            if not isinstance(source, str) or not is_trusted_https_url(
                source, (_VIDEO_HOST,), allow_fragment=False
            ):
                continue
            target = urlsplit(source)
            if target.hostname != _VIDEO_HOST or not target.path.lower().endswith(
                ".mp4"
            ):
                continue
            cover = comment_media_url(
                embed.get("video_img_url"), _MEDIA_HOSTS
            ) or comment_media_url(embed.get("video_first_img"), _MEDIA_HOSTS)
            return VideoContent(
                self.downloader.download(
                    source, default_suffix=".mp4", headers={"Referer": url}
                ),
                cover=self._image_source(cover, url) if cover else None,
                duration=parse_count(embed.get("duration")) or 0,
            )
        return None

    def _image_source(self, image: str, url: str) -> MediaSource:
        return self.downloader.download(
            image, default_suffix=".jpg", headers={"Referer": url}
        )

    async def _fetch_comments(
        self, blog_id: int, post_id: int, url: str
    ) -> list[Comment]:
        payload = await fetch_comment_json(
            self.session,
            "https://www.lofter.com/comment/l1/hotnew.json",
            params={"postId": str(post_id), "blogId": str(blog_id)},
            headers={**MOBILE_PAGE_HEADERS, "Referer": url},
        )
        data = payload.get("data")
        if parse_count(payload.get("code")) != 0 or not isinstance(data, dict):
            return []

        comments: list[Comment] = []
        seen: set[str] = set()
        for key in ("hotList", "list"):
            rows = data.get(key)
            if not isinstance(rows, list):
                continue
            for raw in rows:
                if not isinstance(raw, dict):
                    continue
                comment = self._comment(raw, url, include_replies=True)
                if comment is None or comment.source_id in seen:
                    continue
                if comment.source_id:
                    seen.add(comment.source_id)
                comments.append(comment)
        return comments

    def _comment(
        self, raw: dict[str, Any], url: str, *, include_replies: bool = False
    ) -> Comment | None:
        html = raw.get("content")
        body = article_contents(
            html if isinstance(html, str) else "", url, _MEDIA_HOSTS, self.downloader
        )
        emojis = raw.get("emotes")
        stickers = (
            {
                item["name"]: link
                for item in emojis
                if isinstance(item, dict)
                and isinstance(item.get("name"), str)
                and item["name"]
                and (link := comment_media_url(item.get("url"), _MEDIA_HOSTS))
            }
            if isinstance(emojis, list)
            else {}
        )
        sources = {}
        contents = tuple(
            segment
            for part in body
            for segment in (
                catalog_comment_body(
                    part.text, stickers.keys(), stickers, self.downloader, sources
                )
                if isinstance(part, TextContent)
                else (part,)
            )
        )
        rows = raw.get("l2Comments")
        replies = (
            tuple(
                reply
                for row in rows
                if isinstance(row, dict)
                and (reply := self._comment(row, url)) is not None
            )
            if include_replies and isinstance(rows, list)
            else ()
        )
        if not (contents or replies):
            return None
        author = raw.get("publisherBlogInfo")
        author = author if isinstance(author, dict) else {}
        nickname = author.get("blogNickName") or author.get("blogName")
        avatar = comment_media_url(author.get("bigAvaImg"), _MEDIA_HOSTS)
        recipient = raw.get("replyBlogInfo")
        reply_name = (
            recipient.get("blogNickName") if isinstance(recipient, dict) else None
        )
        published = parse_count(raw.get("publishTime"))
        location = raw.get("ipLocation")
        return Comment(
            author=nickname if isinstance(nickname, str) and nickname else "老福特用户",
            avatar=self._image_source(avatar, url) if avatar else None,
            contents=contents,
            source_id=parse_comment_id(raw.get("id"))
            or parse_comment_id(raw.get("commentId")),
            reply_id=parse_comment_id(raw.get("replyL2CommentId"))
            or parse_comment_id(raw.get("replyL1CommentId")),
            reply_name=reply_name if isinstance(reply_name, str) else "",
            replies=replies,
            pinned=raw.get("top") == 1,
            timestamp=published // 1000 if published is not None else None,
            reply_count=parse_count(raw.get("l2Count")),
            like_count=parse_count(raw.get("likeCount")),
            location=location if isinstance(location, str) else "",
        )
