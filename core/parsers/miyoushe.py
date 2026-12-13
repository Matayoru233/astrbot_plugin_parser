"""Parse public Miyoushe posts."""

import json
from contextlib import suppress
from re import Match, fullmatch
from typing import ClassVar
from urllib.parse import parse_qs, urlsplit

from ..config import PluginConfig
from ..downloaders import AiohttpDownloader
from ..exception import ContentUnavailableError
from ..models import (
    Author,
    Comment,
    ImageContent,
    ParseResult,
    Platform,
    TextContent,
    VideoContent,
)
from ..utils.article import article_contents
from ..utils.comments import comment_media_url, fetch_comment_json, parse_comment_count
from ..utils.url import is_trusted_https_url
from ..utils.webpage import MOBILE_PAGE_HEADERS, read_page_body
from .base import BaseParser, handle


class MiyousheParser(BaseParser):
    """Read public posts with their published images and video attachments."""

    platform: ClassVar[Platform] = Platform("miyoushe", "米游社")
    API_URL = "https://bbs-api.miyoushe.com/post/wapi/getPostFull"
    LEVEL_API_URL = (
        "https://bbs-api.miyoushe.com/community/ugc_community/web/api/level/full/info"
    )
    MEDIA_DOMAINS = ("miyoushe.com", "mihoyo.com")

    def __init__(self, config: PluginConfig) -> None:
        super().__init__(config)
        self.downloader = AiohttpDownloader(config, proxy=self.proxy)
        self._resources.push_async_callback(self.downloader.close)

    @handle(
        "miyoushe.com/",
        r"(?<![\w.@/-])https?://(?:(?:www|m)\.)?miyoushe\.com/"
        r"(?P<game>[a-z0-9-]{1,24})(?:/(?:#/)?|\?[^#\s<>\"']*#/)"
        r"article/(?P<id>[1-9][0-9]{0,19})/?"
        r"(?=$|[\s?#<>\])，。！？])",
    )
    async def _parse_post(self, searched: Match[str]) -> ParseResult:
        """Fetch the public post and build deferred image and video sources.

        Args:
            searched: The matching post link, including its game and post ID.

        Returns:
            Post metadata, body, and media attachments.

        Raises:
            ContentUnavailableError: The requested post is unavailable.
        """
        post_id = searched["id"]
        url = f"https://www.miyoushe.com/{searched['game']}/article/{post_id}"
        headers = MOBILE_PAGE_HEADERS | {"Referer": url}
        async with self.session.get(
            self.API_URL,
            params={"post_id": post_id},
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ContentUnavailableError("米游社帖子暂不可用")
            try:
                payload = json.loads(await read_page_body(response))
            except (ValueError, RecursionError) as exc:
                raise ContentUnavailableError("米游社帖子数据无效") from exc

        match payload:
            case {"retcode": 0, "data": {"post": {"post": dict(post)} as detail}}:
                if str(post.get("post_id")) != post_id:
                    raise ContentUnavailableError("米游社未返回对应的帖子")
            case _:
                raise ContentUnavailableError("米游社帖子不存在或暂不可访问")

        body = post.get("content") or ""
        # Gallery posts use a JSON description, while articles use HTML.
        if body.lstrip().startswith("{"):
            with suppress(ValueError, RecursionError):
                if isinstance(parsed_body := json.loads(body), dict):
                    body = parsed_body.get("describe") or ""
        contents: list = (
            article_contents(body, url, self.MEDIA_DOMAINS, self.downloader)
            if body.lstrip().startswith("<")
            else [TextContent(body.strip())]
            if body.strip()
            else []
        )
        seen = {item.url for item in contents if isinstance(item, ImageContent)}
        images = post.get("images") or [post.get("cover") or ""]
        for image in images:
            if image not in seen and is_trusted_https_url(image, self.MEDIA_DOMAINS):
                contents.append(
                    ImageContent(
                        self.downloader.download(
                            image, default_suffix=".jpg", headers=headers
                        )
                    )
                )
                seen.add(image)

        title = post.get("subject") or ""
        for video in detail.get("vod_list") or []:
            renditions = tuple(
                dict.fromkeys(
                    item["url"]
                    for item in video.get("resolutions") or []
                    if item.get("format", "").lower() == "mp4"
                    and is_trusted_https_url(item.get("url") or "", self.MEDIA_DOMAINS)
                )
            )
            if not renditions:
                continue
            cover = video.get("cover") or ""
            contents.append(
                VideoContent(
                    self.downloader.download(
                        renditions[0],
                        default_suffix=".mp4",
                        headers=headers,
                        backup_urls=renditions[1:],
                    ),
                    cover=self.downloader.download(
                        cover, default_suffix=".jpg", headers=headers
                    )
                    if is_trusted_https_url(cover, self.MEDIA_DOMAINS)
                    else None,
                    title=title,
                    duration=(video.get("duration") or 0) / 1000,
                    format="mp4",
                )
            )

        user = detail.get("user") or {}
        author = None
        if nickname := user.get("nickname"):
            avatar = user.get("avatar_url") or ""
            author = Author(
                nickname,
                avatar=self.downloader.download(
                    avatar, default_suffix=".jpg", headers=headers
                )
                if is_trusted_https_url(avatar, self.MEDIA_DOMAINS)
                else None,
            )
        comments = []
        stat = detail.get("stat")
        total = (
            parse_comment_count(stat.get("reply_num"))
            if isinstance(stat, dict)
            else None
        )
        limit = self.cfg.rules.max_comments or 0
        if limit > 0:
            response = await fetch_comment_json(
                self.session,
                "https://bbs-api.miyoushe.com/post/wapi/getPostReplies",
                params={"post_id": post_id, "is_hot": "true", "size": str(limit)},
                headers=headers,
            )
            match response:
                case {"retcode": 0, "data": {"list": list(rows)} as data}:
                    if (
                        reported := parse_comment_count(data.get("total_reply_num"))
                    ) is not None:
                        total = reported
                    comments = [
                        comment
                        for row in rows[:limit]
                        if (
                            comment := self._read_comment(
                                row, headers, include_replies=True
                            )
                        )
                        is not None
                    ]
        return self.result(
            title=title,
            text="\n".join(
                item.text for item in contents if isinstance(item, TextContent)
            ),
            url=url,
            author=author,
            timestamp=post.get("created_at") or None,
            contents=contents,
            comments=comments,
            comment_count=total,
        )

    def _read_comment(
        self, row: object, headers: dict[str, str], *, include_replies: bool = False
    ) -> Comment | None:
        match row:
            case {"reply": dict(reply), "user": dict(user), "stat": dict(stat)}:
                pass
            case _:
                return None
        parts = []
        pictures = []
        if isinstance(raw := reply.get("struct_content"), str):
            with suppress(ValueError, RecursionError):
                if isinstance(nodes := json.loads(raw), list):
                    for node in nodes:
                        match node:
                            case {"insert": str(text)}:
                                parts.append(text)
                            case {"insert": {"image": str(image)}} if (
                                url := comment_media_url(image, self.MEDIA_DOMAINS)
                            ):
                                pictures.append(
                                    self.downloader.download(
                                        url, default_suffix=".jpg", headers=headers
                                    )
                                )
        text = "".join(parts).strip()
        if not text and not pictures:
            return None
        avatar = comment_media_url(user.get("avatar_url"), self.MEDIA_DOMAINS)
        replies = row.get("sub_replies")
        return Comment(
            author=str(user.get("nickname") or ""),
            avatar=self.downloader.download(
                avatar, default_suffix=".jpg", headers=headers
            )
            if avatar
            else None,
            text=text,
            pictures=tuple(pictures),
            timestamp=parse_comment_count(reply.get("created_at")),
            like_count=parse_comment_count(stat.get("like_num")),
            reply_count=parse_comment_count(stat.get("sub_num")),
            location=str(user.get("ip_region") or ""),
            replies=tuple(
                result
                for child in replies[:5]
                if (result := self._read_comment(child, headers)) is not None
            )
            if include_replies and isinstance(replies, list)
            else (),
        )

    @handle(
        "act.miyoushe.com/ys/ugc_community/mx",
        r"(?<![\w.@/-])https?://act\.miyoushe\.com/ys/ugc_community/mx"
        r"(?=[/?#])[^\s<>\"')\]，。！？]+",
    )
    async def _parse_level(self, searched: Match[str]) -> ParseResult:
        link = urlsplit(searched[0])
        params = parse_qs(link.query) | parse_qs(link.fragment.partition("?")[2])
        level_id = params.get("id", [""])[0]
        region = params.get("region", [""])[0]
        if not fullmatch(r"[1-9][0-9]{0,19}", level_id) or not fullmatch(
            r"[a-z0-9_]{1,24}", region
        ):
            raise ContentUnavailableError("米游社关卡链接缺少有效的编号或区服")
        url = (
            "https://act.miyoushe.com/ys/ugc_community/mx/"
            f"#/pages/level-detail/index?id={level_id}&region={region}"
        )
        headers = MOBILE_PAGE_HEADERS | {"Referer": url.split("#", 1)[0]}
        async with self.session.post(
            self.LEVEL_API_URL,
            json={
                "level_id": int(level_id),
                "region": region,
                "agg_req_list": [
                    {"api_name": "level_detail"},
                    {"api_name": "developer_info"},
                ],
            },
            headers=headers,
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                raise ContentUnavailableError("米游社关卡暂不可用")
            try:
                payload = json.loads(await read_page_body(response))
            except (ValueError, RecursionError) as exc:
                raise ContentUnavailableError("米游社关卡数据无效") from exc

        match payload:
            case {
                "retcode": 0,
                "data": {
                    "resp_map": {
                        "level_detail": {
                            "data": {
                                "level_detail_response": {"level_info": dict(level)}
                            }
                        },
                    } as detail
                },
            } if (
                str(level.get("level_id")) == level_id and level.get("region") == region
            ):
                pass
            case _:
                raise ContentUnavailableError("米游社未返回对应的关卡")

        author = None
        match detail.get("developer_info"):
            case {
                "data": {
                    "developer_news_response": {
                        "developer": {"mys_user_info": {"nickname": str(name)} as user}
                    }
                }
            } if name:
                avatar = user.get("avatar_url") or ""
                author = Author(
                    name,
                    avatar=self.downloader.download(
                        avatar, default_suffix=".jpg", headers=headers
                    )
                    if is_trusted_https_url(avatar, self.MEDIA_DOMAINS)
                    else None,
                )

        contents: list[ImageContent | VideoContent] = []
        for image in level.get("images") or []:
            if isinstance(image, dict) and is_trusted_https_url(
                photo := image.get("url") or "", self.MEDIA_DOMAINS
            ):
                contents.append(
                    ImageContent(
                        self.downloader.download(
                            photo, default_suffix=".jpg", headers=headers
                        )
                    )
                )
        match level.get("video_info"):
            case {"video_url": str(video)} as media if is_trusted_https_url(
                video, self.MEDIA_DOMAINS
            ):
                cover = media.get("video_cover") or ""
                contents.append(
                    VideoContent(
                        self.downloader.download(
                            video, default_suffix=".mp4", headers=headers
                        ),
                        cover=self.downloader.download(
                            cover, default_suffix=".jpg", headers=headers
                        )
                        if is_trusted_https_url(cover, self.MEDIA_DOMAINS)
                        else None,
                    )
                )
        result = self.result(
            title=level.get("level_name") or "",
            text="\n".join(
                dict.fromkeys(
                    value
                    for key in ("level_intro", "desc")
                    if isinstance(value := level.get(key), str) and value.strip()
                )
            ),
            url=url,
            author=author,
            contents=contents,
        )
        return self._with_chat_text(result)
