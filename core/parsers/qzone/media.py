"""Resolve original media for a parsed QQ Zone share."""

from __future__ import annotations

import asyncio
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlsplit

from astrbot.api import logger

from .share_page import (
    QZoneImageRef,
    QZonePost,
    deduplicate,
    first_string,
    normalize_url,
    pick_original_candidate,
)

if TYPE_CHECKING:
    from astrbot.api.star import Context

    from .api import QZoneApiClient


def _feed_image_ref(
    photo: object,
    *,
    index: int,
    topic_id: str | None,
    base_url: str,
) -> QZoneImageRef | None:
    if not isinstance(photo, dict):
        return None
    best, fallback = pick_original_candidate(
        [
            photo.get("raw"),
            photo.get("picrawurl"),
            photo.get("rawurl"),
            photo.get("originurl"),
            photo.get("picbigurl"),
            photo.get("bigurl"),
            photo.get("url"),
            photo.get("picsmallurl"),
            photo.get("smallurl"),
        ],
        base_url,
    )
    if best is None:
        return None
    return QZoneImageRef(
        index=str(index),
        url=best,
        fallback_url=fallback,
        topic_id=topic_id,
        pic_key=first_string(photo, "picKey", "pic_key", "lloc", "pic_id", "id", "key"),
    )


def _feed_is_video(photo: object) -> bool:
    if not isinstance(photo, dict):
        return False
    flag = photo.get("is_video")
    return bool(
        flag is True
        or flag == 1
        or flag == "1"
        or photo.get("videourl")
        or photo.get("video_url")
    )


def _apply_feed_media(
    post: QZonePost,
    feed: object,
    page_url: str,
) -> None:
    if not isinstance(feed, dict):
        return
    photos = feed.get("photos")
    if not isinstance(photos, list):
        return
    topic_id = first_string(
        feed, "albumid", "albumId", "album_id", "topicId", "topicid"
    )
    image_refs: list[QZoneImageRef] = []
    for index, photo in enumerate(photos):
        if not isinstance(photo, dict):
            continue
        if _feed_is_video(photo):
            video_url = next(
                (
                    normalized
                    for value in (
                        photo.get("video_download_url"),
                        photo.get("download_url"),
                        photo.get("videourl"),
                        photo.get("video_url"),
                        photo.get("url3"),
                    )
                    if (normalized := normalize_url(value, page_url))
                ),
                None,
            )
            if video_url:
                post.video_url = video_url
                post.video_unavailable = False
            cover = next(
                (
                    normalized
                    for value in (
                        photo.get("cover_url"),
                        photo.get("pic_url"),
                        photo.get("picsmallurl"),
                        photo.get("url1"),
                        photo.get("url"),
                    )
                    if (normalized := normalize_url(value, page_url))
                ),
                None,
            )
            if cover:
                post.video_cover_url = cover
            post.video_topic_id = topic_id or post.video_topic_id
            post.video_pic_key = (
                first_string(
                    photo,
                    "picKey",
                    "pic_key",
                    "lloc",
                    "videokey",
                    "video_id",
                    "id",
                )
                or post.video_pic_key
            )
            try:
                duration = float(
                    photo.get("video_time")
                    or photo.get("videotime")
                    or photo.get("duration")
                    or 0
                )
            except (TypeError, ValueError, OverflowError):
                duration = 0.0
            if duration >= 1000:
                duration /= 1000
            if duration > 0:
                post.video_duration = duration
            continue

        ref = _feed_image_ref(
            photo,
            index=index,
            topic_id=topic_id,
            base_url=page_url,
        )
        if ref is not None:
            image_refs.append(ref)

    if image_refs:
        post.image_refs = image_refs
        post.image_urls = deduplicate([ref.url for ref in image_refs])


async def upgrade_post_media(
    post: QZonePost,
    page_url: str,
    api: QZoneApiClient,
    *,
    context: Context | None,
    timeout: float,
    media_timeout: float | None = None,
) -> QZonePost:
    """Update the share with original images and video from the media APIs.

    Args:
        post: The post already parsed from the public share page.
        page_url: Share URL containing the owner and feed identifiers.
        api: Client that resolves the media with available credentials.
        context: AstrBot context used to look up connected OneBot adapters.
        timeout: Maximum time in seconds for OneBot credential lookup.

    Returns:
        The post with any original media that could be resolved.
    """
    query = parse_qs(urlsplit(page_url).query)
    host_uin = (query.get("res_uin") or [""])[0]
    cell_id = (query.get("cellid") or [""])[0]
    if not host_uin:
        return post
    await api.load_onebot_cookies(context, timeout)
    if not api.available:
        return post

    # The photo feed includes original media URLs and album and media identifiers.
    try:
        feed_payload = await api.get_photo_feed(
            host_uin=host_uin,
            begintime=(post.timestamp + 1) if post.timestamp else 0,
        )
        feed = api.find_feed(
            feed_payload,
            cell_id=cell_id,
            timestamp=post.timestamp,
        )
        if feed is not None:
            _apply_feed_media(post, feed, page_url)
    except asyncio.CancelledError:
        raise
    except Exception:
        # Keep the public share media if the feed request fails.
        pass

    per_image_timeout = media_timeout or timeout

    async def upgrade_image(ref: QZoneImageRef) -> str:
        if not ref.topic_id or not ref.pic_key:
            return ref.fallback_url or ref.url
        try:
            async with asyncio.timeout(per_image_timeout):
                detail = await api.get_media_detail(
                    host_uin=host_uin,
                    topic_id=ref.topic_id,
                    pic_key=ref.pic_key,
                )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # 单张原图详情超时/失败时退回预览图，别让一张图拖死整条解析。
            logger.debug(f"QQ空间原图详情获取失败，回退预览图: {exc}")
            return ref.fallback_url or ref.url
        if detail is None or not detail.best_image_url:
            return ref.fallback_url or ref.url
        return (
            normalize_url(detail.best_image_url, page_url)
            or ref.fallback_url
            or ref.url
        )

    if post.image_refs:
        upgraded = await asyncio.gather(
            *(upgrade_image(ref) for ref in post.image_refs)
        )
        post.image_urls = deduplicate(list(upgraded))

    if post.video_topic_id and post.video_pic_key:
        detail = await api.get_media_detail(
            host_uin=host_uin,
            topic_id=post.video_topic_id,
            pic_key=post.video_pic_key,
        )
        if detail is not None and detail.is_video:
            if detail.best_video_url:
                post.video_url = (
                    normalize_url(detail.best_video_url, page_url) or post.video_url
                )
                post.video_unavailable = False
            if detail.video_cover_url:
                post.video_cover_url = (
                    normalize_url(detail.video_cover_url, page_url)
                    or post.video_cover_url
                )
            if detail.video_duration > 0:
                post.video_duration = detail.video_duration
    return post
