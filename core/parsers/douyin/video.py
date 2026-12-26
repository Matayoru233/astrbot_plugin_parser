from random import choice
from typing import Any
from urllib.parse import parse_qs, urlparse

from msgspec import Struct, field

from ...utils.url import is_trusted_https_url
from ..base import ParseException


class Avatar(Struct):
    url_list: list[str]


class Author(Struct):
    nickname: str
    avatar_thumb: Avatar | None = None
    avatar_medium: Avatar | None = None

    @property
    def avatar_url(self) -> str | None:
        for avatar in (self.avatar_thumb, self.avatar_medium):
            if avatar and avatar.url_list:
                return choice(avatar.url_list)
        return None


class PlayAddr(Struct):
    uri: str | None = None
    url_list: list[str] = field(default_factory=list)


class Cover(Struct):
    url_list: list[str]


class Video(Struct):
    play_addr: PlayAddr
    play_addr_h264: PlayAddr | None = None
    cover: Cover | None = None
    duration: int = 0


class Image(Struct):
    video: Video | None = None
    url_list: list[str] = field(default_factory=list)
    uri: str | None = None
    width: int | None = None
    height: int | None = None
    alt: str | None = None

    @property
    def clip_urls(self) -> tuple[str, ...]:
        """Return distinct clip URLs with H.264 first when available."""
        if not self.video:
            return ()
        h264 = self.video.play_addr_h264
        return tuple(
            dict.fromkeys(
                [*(h264.url_list if h264 else ()), *self.video.play_addr.url_list]
            )
        )


class Music(Struct):
    play_url: PlayAddr | None = None
    is_restricted: bool = False
    mute_share: bool = False


class AlbumMusic(Struct):
    begin_time: float = 0.0


class VideoData(Struct):
    create_time: int
    author: Author
    desc: str
    images: list[Image] | None = None
    video: Video | None = None
    aweme_id: str | None = None
    music: Music | None = None
    image_album_music_info: AlbumMusic | None = None

    @property
    def music_urls(self) -> tuple[str, ...]:
        """Return the playable background track addresses supplied by Douyin."""
        music = self.music
        if not music or music.mute_share or music.is_restricted or not music.play_url:
            return ()
        address = music.play_url
        domains = ("douyinstatic.com", "douyinvod.com", "douyin.com", "snssdk.com")
        return tuple(
            dict.fromkeys(
                url
                for url in (*address.url_list, address.uri)
                if url and is_trusted_https_url(url, domains)
            )
        )

    @property
    def video_url(self) -> str | None:
        if not self.video or not self.video.play_addr.url_list:
            return None
        return choice(self.video.play_addr.url_list).replace("playwm", "play")

    @property
    def play_token(self) -> str | None:
        if not self.video:
            return None

        play_addr = self.video.play_addr
        if play_addr.uri:
            return play_addr.uri

        for url in play_addr.url_list:
            query = parse_qs(urlparse(url).query)
            if video_id := query.get("video_id"):
                return video_id[0]
        return None

    @property
    def cover_url(self) -> str | None:
        if self.video and self.video.cover and self.video.cover.url_list:
            return choice(self.video.cover.url_list)
        return None


class StoryFilteredError(ParseException):
    """The web share page hid a story work behind Douyin's web filter."""


class WorkDetail(Struct):
    aweme_detail: VideoData | None = None


class FilterItem(Struct):
    aweme_id: str | None = None
    filter_reason: str | None = None


class VideoInfoRes(Struct):
    item_list: list[VideoData] = field(default_factory=list)
    filter_list: list[FilterItem] | None = None
    status_code: int = 0

    @property
    def story_filter_reason(self) -> str | None:
        for entry in self.filter_list or ():
            if entry.filter_reason and "story" in entry.filter_reason:
                return entry.filter_reason
        return None

    @property
    def video_data(self) -> VideoData:
        if len(self.item_list) == 0:
            if reason := self.story_filter_reason:
                raise StoryFilteredError(f"share page filtered story: {reason}")
            raise ParseException("can't find data in videoInfoRes")
        return choice(self.item_list)


class VideoOrNotePage(Struct):
    video_info_res: VideoInfoRes = field(
        name="videoInfoRes", default_factory=VideoInfoRes
    )


class LoaderData(Struct):
    video_page: VideoOrNotePage | None = field(name="video_(id)/page", default=None)
    note_page: VideoOrNotePage | None = field(name="note_(id)/page", default=None)


class RouterData(Struct):
    loader_data: LoaderData = field(name="loaderData", default_factory=LoaderData)
    errors: dict[str, Any] | None = None

    @property
    def video_data(self) -> VideoData:
        if page := self.loader_data.video_page:
            return page.video_info_res.video_data
        elif page := self.loader_data.note_page:
            return page.video_info_res.video_data
        raise ParseException(
            "can't find video_(id)/page or note_(id)/page in router data"
        )
