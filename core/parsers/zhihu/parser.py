"""Parse Zhihu articles, answers, questions, and pins."""

import re
from typing import ClassVar

from bs4 import BeautifulSoup

from ...config import PluginConfig
from ...constants import ANDROID_HEADER, COMMON_HEADER, IOS_HEADER
from ...downloaders import CurlCffiDownloader, YtDlpDownloader
from ...exception import ParseException
from ...login.qr import QRLogin
from ...models import (
    Author,
    Comment,
    Content,
    ImageContent,
    ParseResult,
    Platform,
    QuoteContent,
    SendGroup,
    TextContent,
    VideoContent,
)
from ...utils.comments import comment_media_url, parse_comment_count
from ...utils.cookie import CookieJar
from ..base import BaseParser, handle
from .card import card_body, card_info, format_timestamp, summarize
from .common import ARTICLE_BASE_URL, BASE_URL, join_sections
from .content import (
    build_section_blocks,
    extract_content,
    normalize_text,
    pin_plain_text,
)
from .login import ZhihuLoginProvider
from .models import AuthorData, BodyBlock, BodyItem, Page, Post, Question, VideoEntry
from .request import ZhihuClient

__all__ = ["ZhihuParser"]

_FORWARD_TEXT_LIMIT = 1200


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
    async def _parse_article(self, searched: re.Match[str]) -> ParseResult:
        return await self.parse_article(searched.group("article_id"))

    @handle(
        "/answer/",
        r"www\.zhihu\.com/question/(?P<question_id>\d+)/answer/(?P<answer_id>\d+)(?:[/?#][^\s]*)?",
    )
    async def _parse_answer(self, searched: re.Match[str]) -> ParseResult:
        return await self.parse_answer(
            searched.group("question_id"),
            searched.group("answer_id"),
        )

    @handle(
        "www.zhihu.com/question/",
        r"www\.zhihu\.com/question/(?P<question_id>\d+)(?!\d)(?!/answer)(?:[/?#][^\s]*)?",
    )
    async def _parse_question(self, searched: re.Match[str]) -> ParseResult:
        return await self.parse_question(searched.group("question_id"))

    @handle(
        "www.zhihu.com/pin/",
        r"www\.zhihu\.com/pin/(?P<pin_id>\d+)(?:[/?#][^\s]*)?",
    )
    async def _parse_pin(self, searched: re.Match[str]) -> ParseResult:
        return await self.parse_pin(searched.group("pin_id"))

    async def parse_article(self, article_id: str) -> ParseResult:
        url = f"{ARTICLE_BASE_URL}/p/{article_id}"
        page = await self._client.fetch(
            url, lambda page: page.entity("articles", article_id) is not None
        )
        article = page.entity("articles", article_id)
        if article is None:
            raise ParseException("知乎文章数据不存在")
        post = Post.from_payload(article)
        result = self._build_post_result(url, page, post)
        result.comment_count = post.comments
        await self._add_comments(result, "articles", article_id)
        return result

    async def parse_answer(self, question_id: str, answer_id: str) -> ParseResult:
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
        post = Post.from_payload(answer)
        result = self._build_post_result(
            url, page, post, Question.from_payload(question)
        )
        result.comment_count = post.comments
        await self._add_comments(result, "answers", answer_id)
        return result

    async def _add_comments(self, result: ParseResult, kind: str, item_id: str) -> None:
        limit = self.cfg.rules.max_comments or 0
        if limit <= 0:
            return
        try:
            page = await self._client.fetch(
                f"{BASE_URL}/api/v4/comment_v5/{kind}/{item_id}/root_comment?order_by=score&limit={limit}",
                lambda page: isinstance(page.data.get("data"), list),
                json_endpoint=True,
            )
        except (ParseException, TimeoutError, RecursionError):
            return
        domains = ("zhimg.com", "zhihu.com")
        for row in page.data["data"][:limit]:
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
            result.comments.append(
                Comment(
                    author=str(user.get("name") or ""),
                    text=text,
                    pictures=tuple(pictures),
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
        if (
            isinstance(counts, dict)
            and (total := parse_comment_count(counts.get("total_counts"))) is not None
        ):
            result.comment_count = total

    def _build_post_result(
        self, url: str, page: Page, post: Post, question: Question | None = None
    ) -> ParseResult:
        """Build the preview and forwarding groups for an article or answer.

        Args:
            url: Canonical link for the result.
            page: Page state and media request headers.
            post: The article or answer body and metadata.
            question: The parent question for an answer.

        Returns:
            The result to render and send.
        """
        body = extract_content(post.html, page.data, page_url=url)
        body_text = body.text or post.excerpt
        blocks = build_section_blocks(None, body.blocks, body_text)
        text, overflow = card_body(blocks, body_text, self.mycfg.card_text_limit)
        author = self._build_author(post.author, page)
        date = format_timestamp(post.timestamp, self.cfg.timezone)
        if question is None:
            kind, title, title_label = "文章", post.title, "标题"
            author_label, time_label = "作者", "发布时间"
        else:
            kind, title, title_label = "回答", question.title, "问题"
            author_label, time_label = "答主", "回答时间"
        header = join_sections(
            [
                f"{title_label}: {normalized_title}"
                if (normalized_title := normalize_text(title))
                else "",
                f"{author_label}: {author.name}" if author else "",
                f"专栏: {post.column}" if post.column and question is None else "",
                f"{time_label}: {date}" if date else "",
            ]
        )
        contents, groups = self._build_send_groups(
            blocks,
            page,
            header=header,
            text_in_card=True,
            forward_full_text=overflow,
        )
        return self.result(
            title=title or f"知乎{kind}",
            text=text or "",
            author=author,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            send_groups=groups,
            extra={
                "info": card_info(
                    kind,
                    ("赞同", post.voteups),
                    ("评论", post.comments),
                    ("收藏", post.favorites),
                    column=post.column if question is None else "",
                ),
            },
        )

    async def parse_question(self, question_id: str) -> ParseResult:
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

        post = Post.from_payload(answer)
        body = extract_content(post.html, answer_page.data, page_url=answer_url)
        body_text = body.text or normalize_text(post.excerpt)
        author = self._build_author(post.author, answer_page)
        date = format_timestamp(post.timestamp, self.cfg.timezone)
        header = join_sections(
            [
                f"问题: {title}" if (title := normalize_text(question.title)) else "",
                f"首条回答作者: {author.name}" if author else "",
                f"首条回答时间: {date}" if date else "",
            ]
        )
        blocks = build_section_blocks("默认排序首条回答:", body.blocks, body_text)
        contents, groups = self._build_send_groups(blocks, answer_page, header=header)
        first_text = next(
            (
                block.value
                for block in body.blocks
                if isinstance(block, BodyBlock) and block.kind == "text"
            ),
            "",
        )
        result = self.result(
            title=question.title or "知乎问题",
            text=summarize(question.detail, post.excerpt, first_text, body_text) or "",
            author=author,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            send_groups=groups,
            extra={
                "info": card_info(
                    "问题",
                    ("回答", question.answer_count),
                    ("关注", question.follower_count),
                    ("浏览", question.visit_count),
                )
            },
        )
        result.comment_count = parse_comment_count(
            question_data.get("commentCount", question_data.get("comment_count"))
        )
        await self._add_comments(result, "questions", question_id)
        return result

    async def parse_pin(self, pin_id: str) -> ParseResult:
        url = f"{BASE_URL}/pin/{pin_id}"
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
                    )
                )
            ),
            json_endpoint=True,
        )
        post = Post.from_payload(page.data)
        body_html = str(
            page.data.get("content_html") or page.data.get("contentHtml") or ""
        )
        body = extract_content(body_html, page.data, page_url=url)
        body_text = body.text or pin_plain_text(page.data)
        author = self._build_author(post.author, page)
        date = format_timestamp(post.timestamp, self.cfg.timezone)
        header = join_sections(
            [
                f"作者: {author.name}" if author else "",
                f"发布时间: {date}" if date else "",
            ]
        )
        blocks = build_section_blocks(None, body.blocks, body_text)
        contents, groups = self._build_send_groups(blocks, page, header=header)
        first_text = next(
            (
                block.value
                for block in body.blocks
                if isinstance(block, BodyBlock) and block.kind == "text"
            ),
            "",
        )
        return self.result(
            title=summarize(body_html, first_text, body_text) or "知乎想法",
            author=author,
            timestamp=post.timestamp,
            url=url,
            contents=contents,
            send_groups=groups,
            extra={
                "info": card_info(
                    "想法", ("赞同", post.voteups), ("评论", post.comments)
                )
            },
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
        )

    def _build_send_groups(
        self,
        blocks: list[BodyItem],
        page: Page,
        *,
        header: str,
        text_in_card: bool = False,
        forward_full_text: bool = False,
    ) -> tuple[list[Content], list[SendGroup]]:
        """Build the ordered body and its chat delivery groups.

        Args:
            blocks: Ordered body blocks, including any section heading.
            page: The fetched page with its request headers and browser profile.
            header: Metadata shown before the forwarded body.
            text_in_card: Whether the body is displayed in a standalone card.
            forward_full_text: Whether to forward the full body after a truncated card.

        Returns:
            Body contents in document order and their send groups.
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
                contents.append(
                    VideoContent(
                        source, cover=cover, format="mp4" if is_playlist else ""
                    )
                )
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
                if block.kind == "quote":
                    quote = "\n".join(
                        line[1:].removeprefix(" ") for line in block.value.splitlines()
                    )
                    contents.append(QuoteContent(quote))
                else:
                    contents.append(TextContent(block.value.strip()))

        primary: list[Content] = []
        videos: list[VideoContent] = []
        send_text = not text_in_card or forward_full_text
        pending = [header] if send_text and header else []

        def flush_text() -> None:
            text = join_sections(pending)
            pending.clear()
            while forward_full_text and len(text) > _FORWARD_TEXT_LIMIT:
                end = text.rfind("\n", 0, _FORWARD_TEXT_LIMIT + 1)
                if end < _FORWARD_TEXT_LIMIT // 2:
                    end = _FORWARD_TEXT_LIMIT
                primary.append(TextContent(text[:end]))
                text = text[end:]
            if text:
                primary.append(TextContent(text))

        for content in contents:
            if isinstance(content, ImageContent):
                flush_text()
                primary.append(content)
            elif isinstance(content, VideoContent):
                videos.append(content)
            elif send_text and isinstance(content, TextContent):
                pending.append(content.text)
            elif send_text and isinstance(content, QuoteContent):
                pending.append(content.plain_text)
        flush_text()

        groups = []
        if text_in_card:
            if primary:
                groups.append(SendGroup(contents=primary, render_card=True))
        elif primary:
            groups.append(SendGroup(contents=primary, render_card=True))
        groups.extend(SendGroup(contents=[video]) for video in videos)
        return contents, groups
