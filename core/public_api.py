"""Adapt the internal parser to AstrBot's cross-plugin service contract."""

from contextlib import aclosing

from ..service_protocol import (
    AuthorInfo,
    ContentItem,
    MediaAsset,
    MediaKind,
    MediaParser,
    ParseResponse,
    PlatformCapability,
    SearchResponse,
)
from .exception import DownloadLimitException, ParseException
from .models import (
    AudioContent,
    FileContent,
    GraphicsContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    MediaSource,
    ParseResult,
    PollContent,
    QuoteContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .service import ParserService

_MEDIA_KINDS: dict[type[MediaSource], MediaKind] = {
    AudioContent: "audio",
    LivePhotoContent: "dynamic",
    FileContent: "file",
    GraphicsContent: "graphics",
    ImageContent: "image",
    VideoContent: "video",
}


class MediaParserImpl(MediaParser):
    """Expose parser capabilities through serializable service responses."""

    def __init__(self, service: ParserService) -> None:
        self._service = service

    async def list_platforms(self) -> list[PlatformCapability]:
        searchable = {
            platform.name for platform in self._service.searchable_platforms()
        }
        return [
            {
                "name": platform.name,
                "display_name": platform.display_name,
                "supports_search": platform.name in searchable,
            }
            for platform in self._service.enabled_platforms()
        ]

    async def search(
        self,
        query: str,
        *,
        platform: str | None = None,
        page: int = 1,
        limit: int = 10,
    ) -> SearchResponse:
        query = query.strip()
        if not query or page < 1 or limit < 1:
            raise ValueError("A search requires a query and positive page and limit.")
        batch = await self._service.search_batch(
            query, platform_name=platform or "", page=page, count=limit
        )
        return {
            "platform": batch.platform or None,
            "attempted_platforms": batch.attempted_platforms,
            "results": [result.to_dict() for result in batch.results],
        }

    async def parse(
        self,
        url: str,
        *,
        platform: str | None = None,
        download_media: bool = False,
    ) -> ParseResponse:
        url = url.strip()
        if not url:
            raise ValueError("A URL or supported identifier is required.")
        try:
            result = await self._service.parse_url(url, platform_name=platform)
        except ParseException as exc:
            raise RuntimeError(str(exc)) from exc

        assets: dict[MediaSource, MediaAsset] = {}
        response = self._serialize(result, assets)
        if download_media and assets:
            async with aclosing(
                self._service.load_media(result, sources=assets)
            ) as updates:
                async for update in updates:
                    asset = assets[update.source]
                    asset["url"] = update.source.url or None
                    if update.path is not None:
                        asset["path"] = str(update.path)
                        asset["size_bytes"] = update.size_bytes
                    else:
                        asset["error"] = (
                            "limit"
                            if isinstance(update.error, DownloadLimitException)
                            else "unavailable"
                        )
        return response

    def _serialize(
        self, result: ParseResult, assets: dict[MediaSource, MediaAsset]
    ) -> ParseResponse:
        """Serialize post contents in order and collect the exposed media sources.

        Args:
            result: The parsed post to serialize.
            assets: Payloads keyed by original source so one download can update
                every reference to the same media.

        Returns:
            The post payload, including any repost.
        """

        def media_asset(source: MediaSource) -> MediaAsset:
            origin = source.origin
            if origin not in assets:
                assets[origin] = {
                    "url": origin.url or None,
                    "path": None,
                    "size_bytes": None,
                    "error": None,
                }
            return assets[origin]

        author: AuthorInfo | None = None
        if result.author is not None:
            avatar = result.author.avatar
            author = {
                "name": result.author.name,
                "description": result.author.description,
                "avatar": media_asset(avatar) if avatar is not None else None,
            }

        contents: list[ContentItem] = []
        for content in result.contents:
            if isinstance(content, TextContent):
                contents.append({"kind": "text", "text": content.text})
                continue
            if isinstance(
                content, (LinkContent, PollContent, QuoteContent, StickerContent)
            ):
                text = (
                    content.fallback_text
                    if isinstance(content, StickerContent)
                    else content.plain_text
                )
                if isinstance(content, LinkContent) and content.preview is not None:
                    contents.append(
                        {
                            "kind": "graphics",
                            "text": text,
                            "media": media_asset(content.preview),
                        }
                    )
                else:
                    contents.append({"kind": "text", "text": text})
                continue
            if not isinstance(content, MediaSource):
                continue

            kind = _MEDIA_KINDS.get(type(content), "file")
            if isinstance(content, VideoContent) and content.animated:
                kind = "dynamic"
            item: ContentItem = {
                "kind": kind,
                "media": media_asset(content),
            }
            if isinstance(content, FileContent):
                item["name"] = content.name
            if isinstance(content, GraphicsContent):
                item["text"] = content.text
            if isinstance(content, (AudioContent, VideoContent)):
                if content.cover is not None:
                    item["cover"] = media_asset(content.cover)
            if isinstance(content, LivePhotoContent) and content.preview is not None:
                item["cover"] = media_asset(content.preview)
            contents.append(item)

        return {
            "platform": {
                "name": result.platform.name,
                "display_name": result.platform.display_name,
            },
            "url": result.url,
            "title": result.title,
            "text": result.text,
            "timestamp": result.timestamp,
            "author": author,
            "contents": contents,
            "repost": self._serialize(result.repost, assets)
            if result.repost is not None
            else None,
        }
