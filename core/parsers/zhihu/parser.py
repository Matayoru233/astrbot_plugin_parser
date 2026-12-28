"""Parse Zhihu articles, answers, questions, and pins."""

import re
from dataclasses import replace
from typing import ClassVar
from urllib.parse import urlsplit

from bs4 import BeautifulSoup

from ...cache import Page as CommentPage
from ...cache import PagePosition
from ...config import PluginConfig
from ...constants import ANDROID_HEADER, COMMON_HEADER, IOS_HEADER
from ...downloaders import CurlCffiDownloader, YtDlpDownloader
from ...exception import ParseException
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    CommentThread,
    Content,
    ImageContent,
    MarkdownContent,
    Platform,
    Post,
    PostReferenceContent,
    TextContent,
    VideoContent,
)
from ...utils.comments import comment_media_url, parse_comment_count, parse_comment_id
from ...utils.cookie import CookieJar
from ...utils.url import is_trusted_https_url
from ..base import BaseParser, handle
from .card import card_info, summarize
from .common import ARTICLE_BASE_URL, BASE_URL
from .content import (
    build_section_blocks,
    extract_content,
    normalize_text,
    pin_plain_text,
)
from .login import ZhihuLoginProvider
from .models import (
    AuthorData,
    BodyBlock,
    BodyItem,
    Page,
    PostData,
    Question,
    VideoEntry,
)
from .request import ZhihuClient

__all__ = ["ZhihuParser"]


class ZhihuParser(BaseParser):
    """知乎解析器"""

    platform: ClassVar[Platform] = Platform(name="zhihu", display_name="知乎")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.zhihu
        login = QRLogin(config, ZhihuLoginProvider)
        self.login_flow = login.run
        self.check_login = login.check
        self.headers.update(
            {
                "accept": (
                    "text/html,application/xhtml+xml,application/xml;q=0.9,"
                    "image/avif,image/webp,image/apng,*/*;q=0.8"
                ),
                "accept-language": "zh-CN,zh;q=0.9,en;q=0.8",
                "referer": f"{BASE_URL}/",
                "origin": BASE_URL,
                "cache-control": "no-cache",
                "pragma": "no-cache",
            }
        )
        self._client = ZhihuClient(
            headers=self.headers,
            ios_headers=IOS_HEADER.copy(),
            android_headers=ANDROID_HEADER.copy(),
            cookie_jar=CookieJar(config, self.mycfg, domain="zhihu.com"),
            proxy=self.proxy,
            timeout=config.network.common_timeout,
        )
        self.downloader = CurlCffiDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    @handle(
        "zhuanlan.zhihu.com/p/",
        r"zhuanlan\.zhihu\.com/p/(?P<article_id>\d+)(?:[/?#][^\s]*)?",
    )
    async def _parse_article(self, searched: re.Match[str]) -> Post:
        return await self.parse_article(searched.group("article_id"))

    @handle(
        "/answer/",
        r"www\.zhihu\.com/question/(?P<question_id>\d+)/answer/(?P<answer_id>\d+)(?:[/?#][^\s]*)?",
    )
    async def _parse_answer(self, searched: re.Match[str]) -> Post:
        return await self.parse_answer(
            searched.group("question_id"),
            searched.group("answer_id"),
        )

    @handle(
        "www.zhihu.com/question/",
        r"www\.zhihu\.com/question/(?P<question_id>\d+)(?!\d)(?!/answer)(?:[/?#][^\s]*)?",
    )
    async def _parse_question(self, searched: re.Match[str]) -> Post:
        return await self.parse_question(searched.group("question_id"))

    @handle(
        "www.zhihu.com/pin/",
        r"www\.zhihu\.com/pin/(?P<pin_id>\d+)(?:[/?#][^\s]*)?",
    )
    async def _parse_pin(self, searched: re.Match[str]) -> Post:
        return await self.parse_pin(searched.group("pin_id"))

    async def parse_article(self, article_id: str) -> Post:
        url = f"{ARTICLE_BASE_URL}/p/{article_id}"
        page = await self._client.fetch(
            url, lambda page: page.entity("articles", article_id) is not None
        )
        article = page.entity("articles", article_id)
        if article is None:
            raise ParseException("知乎文章数据不存在")
        post_data = PostData.from_payload(article)
        post = self._build_post(url, page, post_data)
        post.source_id = article_id
        post.comment_count = post_data.comments
        await self._add_comments(post, "articles", article_id)
        return post

    async def parse_answer(self, question_id: str, answer_id: str) -> Post:
        url = f"{BASE_URL}/question/{question_id}/answer/{answer_id}"
        page = await self._client.fetch(
            url,
            lambda page: (
                page.entity("answers", answer_id) is not None
                and page.entity("questions", question_id) is not None
            ),
        )
        answer = page.entity("answers", answer_id)
        question = page.entity("questions", question_id)
        if answer is None or question is None:
            raise ParseException("知乎回答数据不存在")
        post_data = PostData.from_payload(answer)
        post = self._build_post(url, page, post_data, Question.from_payload(question))
        post.source_id = answer_id
        post.comment_count = post_data.comments
        await self._add_comments(post, "answers", answer_id)
        return post

    async def _add_comments(self, post: Post, kind: str, item_id: str) -> None:
        post.comments, total, post.comment_thread = await self._initial_comments(
            kind, item_id
        )
        if total is not None:
            post.comment_count = total

    async def get_comment_page(
        self, thread: CommentThread, position: PagePosition | None
    ) -> CommentPage[Comment]:
        """Read one Zhihu comment page from the same resource and endpoint."""
        endpoint = f"{BASE_URL}/api/v4/comment_v5/{thread.kind}/{thread.source_id}/root_comment"
        limit = self.cfg.collection.max_comments
        if position is None:
            url = f"{endpoint}?order_by=score&limit={limit}"
        elif isinstance(position, str):
            url = f"{endpoint}?{position}"
        else:
            raise ParseException("Invalid Zhihu comment position")
        try:
            page = await self._client.fetch(
                url,
                lambda page: isinstance(page.data.get("data"), list),
                json_endpoint=True,
            )
        except (TimeoutError, RecursionError) as exc:
            raise ParseException("Zhihu comments request failed") from exc
        comments = []
        domains = ("zhimg.com", "zhihu.com")
        for row in page.data["data"]:
            match row:
                case {"content": str(html), "author": dict(user)}:
                    pass
                case _:
                    continue
            soup = BeautifulSoup(html, "html.parser")
            for tag in soup.select("script, style, template"):
                tag.decompose()
            pictures = []
            for image in soup.select("a.comment_img[href], img[src]"):
                if source := comment_media_url(
                    image.get("href") or image.get("src"), domains
                ):
                    pictures.append(
                        self.downloader.download(source, default_suffix=".jpg")
                    )
                if image.name == "img":
                    image.replace_with(str(image.get("alt") or ""))
            text = soup.get_text().strip()
            if not text and not pictures:
                continue
            avatar = comment_media_url(user.get("avatar_url"), domains)
            tags = row.get("comment_tag")
            location = (
                next(
                    (
                        str(tag.get("text") or "")
                        for tag in tags
                        if isinstance(tag, dict) and tag.get("type") == "ip_info"
                    ),
                    "",
                )
                if isinstance(tags, list)
                else ""
            )
            comments.append(
                Comment(
                    source_id=parse_comment_id(row.get("id")),
                    author=str(user.get("name") or ""),
                    contents=(
                        *((TextContent(text),) if text else ()),
                        *(ImageContent(source) for source in pictures),
                    ),
                    avatar=self.downloader.download(avatar, default_suffix=".jpg")
                    if avatar
                    else None,
                    timestamp=parse_comment_count(row.get("created_time")),
                    like_count=parse_comment_count(row.get("like_count")),
                    reply_count=parse_comment_count(row.get("child_comment_count")),
                    location=location,
                )
            )
        counts = page.data.get("counts")
        total = (
            parse_comment_count(counts.get("total_counts"))
            if isinstance(counts, dict)
            else None
        )
        paging = page.data.get("paging")
        next_position = None
        preview_only = False
        if isinstance(paging, dict) and paging.get("is_end") is not True:
            candidate = paging.get("next")
            if (
                isinstance(candidate, str)
                and is_trusted_https_url(
                    candidate, ("www.zhihu.com",), allow_fragment=False
                )
                and urlsplit(candidate).hostname == "www.zhihu.com"
                and urlsplit(candidate).path == urlsplit(endpoint).path
            ):
                next_position = urlsplit(candidate).query or None
                preview_only = next_position is None and bool(page.data["data"])
            else:
                preview_only = bool(page.data["data"])
        elif not isinstance(paging, dict):
            preview_only = bool(page.data["data"])
        return CommentPage(
            tuple(comments), next_position, total, first_page_only=preview_only
        )

    def _build_post(
        self,
        url: str,
        page: Page,
        post_data: PostData,
        question: Question | None = None,
    ) -> Post:
        """Build the ordered content of an article or answer.

        Args:
            url: Canonical link for the post.
            page: Page state and media request headers.
            post_data: The article or answer body and metadata.
            question: The parent question for an answer.

        Returns:
            The article or answer and its source metadata.
        """
        body = extract_content(post_data.html, page.data, page_url=url)
        body_text = body.text or post_data.excerpt
        blocks = build_section_blocks(None, body.blocks, body_text)
        author = self._build_author(post_data.author, page)
        kind, title = (
            ("文章", post_data.title) if question is None else ("回答", question.title)
        )
        return Post(
            platform=self.platform,
            title=title or f"知乎{kind}",
            summary=normalize_text(post_data.excerpt),
            author=author,
            timestamp=post_data.timestamp,
            updated_at=post_data.updated_at,
            url=url,
            contents=self._build_contents(blocks, page),
            like_count=post_data.voteups,
            favorite_count=post_data.favorites,
            extra={
                "info": card_info(
                    kind,
                    ("评论", post_data.comments),
                    column=post_data.column if question is None else "",
                ),
            },
        )

    async def parse_question(self, question_id: str) -> Post:
        url = f"{BASE_URL}/question/{question_id}"
        page = await self._client.fetch(
            url,
            lambda page: (
                page.entity("questions", question_id) is not None
                and page.first_answer_id(question_id) is not None
            ),
        )
        question_data = page.entity("questions", question_id)
        answer_id = page.first_answer_id(question_id)
        if question_data is None or answer_id is None:
            raise ParseException("知乎问题页未找到默认排序首条回答")

        question = Question.from_payload(question_data)
        answer_url = f"{url}/answer/{answer_id}"
        answer_page = page
        answer = page.entity("answers", answer_id)
        if (
            answer is None
            or not answer.get("content")
            or answer.get("contentNeedTruncated")
        ):
            answer_page = await self._client.fetch(
                answer_url,
                lambda page: (
                    page.entity("answers", answer_id) is not None
                    and page.entity("questions", question_id) is not None
                ),
            )
            answer = answer_page.entity("answers", answer_id)
            if answer is None:
                raise ParseException("知乎首条回答数据不存在")

        post = PostData.from_payload(answer)
        body = extract_content(post.html, answer_page.data, page_url=answer_url)
        body_text = body.text or normalize_text(post.excerpt)
        author = self._build_author(post.author, answer_page)
        blocks = build_section_blocks("默认排序首条回答:", body.blocks, body_text)
        details = extract_content(question.detail, {}, page_url=url)
        result = Post(
            platform=self.platform,
            source_id=question_id,
            title=question.title or "知乎问题",
            author=author,
            timestamp=post.timestamp,
            updated_at=question.updated_at,
            view_count=question.visit_count,
            url=url,
            contents=[
                *self._build_contents(details.blocks, page),
                *self._build_contents(blocks, answer_page),
            ],
            extra={
                "info": card_info(
                    "问题",
                    ("回答", question.answer_count),
                    ("关注", question.follower_count),
                )
            },
        )
        result.comment_count = parse_comment_count(
            question_data.get("commentCount", question_data.get("comment_count"))
        )
        await self._add_comments(result, "questions", question_id)
        return result

    async def parse_pin(self, pin_id: str) -> Post:
        page = await self._client.fetch(
            f"{BASE_URL}/api/v4/pins/{pin_id}?include=content,content_html,created_time,updated_time,author,origin_pin",
            lambda page: (
                "error" not in page.data
                and str(
                    page.data.get("id")
                    or page.data.get("pin_id")
                    or page.data.get("pinId")
                    or pin_id
                )
                == pin_id
                and any(
                    page.data.get(key) is not None
                    for key in (
                        "content_html",
                        "contentHtml",
                        "content",
                        "author",
                        "created_time",
                        "updated_time",
                        "origin_pin",
                        "originPin",
                    )
                )
            ),
            json_endpoint=True,
        )
        result = self._build_pin(page, pin_id)
        data = page.data
        parent = result
        seen_ids = {pin_id}
        while isinstance(
            original := data.get("origin_pin") or data.get("originPin"), dict
        ):
            origin_id = str(
                original.get("id")
                or original.get("pin_id")
                or original.get("pinId")
                or ""
            )
            if origin_id in seen_ids or not re.fullmatch(r"[0-9]+", origin_id):
                break
            seen_ids.add(origin_id)
            original_post = self._build_pin(replace(page, data=original), origin_id)
            parent.contents.append(
                PostReferenceContent(original_post, relation="quote")
            )
            parent, data = original_post, original
        return result

    def _build_pin(self, page: Page, pin_id: str) -> Post:
        url = f"{BASE_URL}/pin/{pin_id}"
        data = {
            key: value
            for key, value in page.data.items()
            if key not in ("origin_pin", "originPin")
        }
        post = PostData.from_payload(data)
        body_html = str(data.get("content_html") or data.get("contentHtml") or "")
        body = extract_content(body_html, data, page_url=url)
        body_text = body.text or pin_plain_text(data)
        author = self._build_author(post.author, page)
        blocks = build_section_blocks(None, body.blocks, body_text)
        first_text = next(
            (
                block.value
                for block in body.blocks
                if isinstance(block, BodyBlock) and block.kind == "text"
            ),
            "",
        )
        return Post(
            platform=self.platform,
            source_id=pin_id,
            title=summarize(body_html, first_text, body_text) or "知乎想法",
            author=author,
            timestamp=post.timestamp,
            updated_at=post.updated_at,
            url=url,
            contents=self._build_contents(blocks, page),
            comment_count=post.comments,
            like_count=post.voteups,
            favorite_count=post.favorites,
            extra={"info": "想法"},
        )

    def _build_author(self, author: AuthorData | None, page: Page) -> Author | None:
        if author is None:
            return None
        return Author(
            author.name,
            avatar=self.downloader.download(
                author.avatar_url,
                default_suffix=".jpg",
                headers=page.headers,
                impersonate=page.browser,
            )
            if author.avatar_url
            else None,
            description=normalize_text(author.headline),
            source_id=author.source_id,
            profile_url=f"{BASE_URL}{author.profile_path}"
            if author.profile_path
            else None,
        )

    def _build_contents(self, blocks: list[BodyItem], page: Page) -> list[Content]:
        """Build the ordered body.

        Args:
            blocks: Ordered body blocks, including any section heading.
            page: The fetched page with its request headers and browser profile.

        Returns:
            Body contents in document order.
        """
        contents: list[Content] = []
        for block in blocks:
            if isinstance(block, VideoEntry):
                is_playlist = ".m3u8" in block.url.lower()
                if is_playlist:
                    source = self.ytdlp.download_video_relaxed(
                        block.url, headers=page.headers
                    )
                    source.url = block.url
                else:
                    source = self.downloader.download(
                        block.url,
                        default_suffix=".mp4",
                        headers=page.headers,
                        impersonate=page.browser,
                    )
                cover = (
                    self.downloader.download(
                        block.cover_url,
                        default_suffix=".jpg",
                        headers=page.headers,
                        impersonate=page.browser,
                    )
                    if block.cover_url
                    else None
                )
                contents.append(VideoContent(source, cover=cover))
            elif block.kind == "image":
                contents.append(
                    ImageContent(
                        self.downloader.download(
                            block.value,
                            default_suffix=".jpg",
                            headers=page.headers,
                            impersonate=page.browser,
                        ),
                        alt=block.alt,
                        dimensions=block.dimensions,
                    )
                )
            elif block.value.strip():
                component = MarkdownContent if block.kind == "markdown" else TextContent
                contents.append(component(block.value.strip()))

        return contents
