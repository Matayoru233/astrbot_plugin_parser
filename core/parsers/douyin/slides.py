from msgspec import Struct, field

from .video import VideoData


class SlidesInfo(Struct):
    aweme_details: list[VideoData] = field(default_factory=list)
