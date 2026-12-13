"""Parse a Linux DO topic and its available replies."""

import json
from contextlib import suppress
from datetime import datetime
from re import Match
from typing import ClassVar
from urllib.parse import urljoin, urlsplit

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import (
    ContentUnavailableError,
    LoginRequiredError,
    ParseException,
    VerificationRequiredError,
)
from ..models import Author, Comment, ParseResult, Platform, SendGroup, TextContent
from ..utils.article import article_contents
from ..utils.comments import html_comment_content, parse_comment_count
from ..utils.cookie import CookieJar
from ..utils.url import is_trusted_https_url
from ..utils.webpage import read_page_body
from .base import BaseParser, handle

_ORIGIN = "https://linux.do/"
_MEDIA_DOMAINS = ("linux.do", "ldstatic.com")


class LinuxDoParser(BaseParser):
    """Read the first post of a Linux DO topic through its Discourse JSON endpoint."""

    platform: ClassVar[Platform] = Platform("linuxdo", "Linux DO")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.cookies = CookieJar(config, config.parser.linuxdo, domain="linux.do")
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "linux.do/t/",
        r"(?<![\w.@/-])https?://linux\.do/t/(?:(?![0-9]+/)[^/\s?#<>\[\]()]+/)?"
        r"(?P<id>[1-9][0-9]{0,18})(?:\.json)?(?=$|[/\s?#<>\])，。！？])",
    )
    async def _parse_topic(self, searched: Match[str]) -> ParseResult:
        topic_id = searched["id"]
        url = f"{_ORIGIN}t/topic/{topic_id}"
        endpoint = f"{url}.json"
        headers = {"Accept": "application/json"}
        if cookie := self.cookies.get_cookie_header_for_url(endpoint):
            headers["Cookie"] = cookie
        async with self.session.get(
            endpoint, headers=headers, allow_redirects=False
        ) as response:
            if response.headers.get("cf-mitigated") == "challenge":
                raise VerificationRequiredError("Linux DO 要求完成网页验证")
            if response.status == 401 or (
                response.status in (301, 302, 303, 307, 308)
                and urlsplit(response.headers.get("Location", "")).path == "/login"
            ):
                raise LoginRequiredError("该 Linux DO 主题需要有效的登录 Cookie")
            if response.status in (403, 404, 410):
                raise ContentUnavailableError("Linux DO 主题不存在或当前账号无权访问")
            response.raise_for_status()
            try:
                topic = json.loads(await read_page_body(response))
            except ValueError as exc:
                raise ParseException("Linux DO 返回了无效的主题数据") from exc

        if (
            not isinstance(topic, dict)
            or str(topic.get("id")) != topic_id
            or topic.get("archetype") == "private_message"
        ):
            raise ContentUnavailableError("Linux DO 主题不存在或不可分享")
        posts = (topic.get("post_stream") or {}).get("posts") or []
        post = next(
            (
                item
                for item in posts
                if isinstance(item, dict) and item.get("post_number") == 1
            ),
            None,
        )
        if not post or not (body := post.get("cooked")):
            raise ContentUnavailableError("Linux DO 主题未返回主帖正文")

        contents = article_contents(body, url, _MEDIA_DOMAINS, self.downloader)
        title = topic.get("title") or ""
        name = post.get("display_username") or post.get("name") or post.get("username")
        avatar_template = post.get("avatar_template") or ""
        avatar = urljoin(url, avatar_template.replace("{size}", "288"))
        author = (
            Author(
                name,
                avatar=self.downloader.download(
                    avatar, default_suffix=".jpg", headers={"Referer": url}
                )
                if avatar_template and is_trusted_https_url(avatar, _MEDIA_DOMAINS)
                else None,
            )
            if name
            else None
        )
        timestamp = None
        if isinstance(created_at := post.get("created_at"), str):
            with suppress(ValueError):
                timestamp = int(datetime.fromisoformat(created_at).timestamp())
        comments = []
        limit = self.cfg.rules.max_comments or 0
        if limit > 0:
            for reply in posts:
                match reply:
                    case {"post_number": int(number), "cooked": str(html)} if (
                        number > 1 and html
                    ):
                        comment = self._read_reply(reply, html, url)
                        if comment is not None:
                            comments.append(comment)
                        if len(comments) == limit:
                            break
        total = parse_comment_count(topic.get("posts_count"))
        return self.result(
            url=url,
            title=title,
            author=author,
            timestamp=timestamp,
            text="\n".join(
                item.text for item in contents if isinstance(item, TextContent)
            ),
            contents=contents,
            comments=comments,
            comment_count=max(0, total - 1) if total is not None else None,
            send_groups=[
                SendGroup(contents=[TextContent(title), *contents], render_card=False)
            ],
        )

    def _read_reply(self, reply: dict, html: str, url: str) -> Comment | None:
        text, pictures = html_comment_content(
            html, url, _MEDIA_DOMAINS, self.downloader
        )
        if not text and not pictures:
            return None
        name = (
            reply.get("display_username") or reply.get("name") or reply.get("username")
        )
        timestamp = None
        if isinstance(created := reply.get("created_at"), str):
            with suppress(ValueError, OverflowError, OSError):
                timestamp = int(datetime.fromisoformat(created).timestamp())
        return Comment(
            author=name if isinstance(name, str) else "",
            text=text,
            pictures=pictures,
            timestamp=timestamp,
            like_count=parse_comment_count(reply.get("reaction_users_count")),
            reply_count=parse_comment_count(reply.get("reply_count")),
        )
