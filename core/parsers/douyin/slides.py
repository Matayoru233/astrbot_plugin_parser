from msgspec import Struct, field

from .video import Author, Image


class SlidesData(Struct):
    author: Author
    desc: str
    create_time: int
    images: list[Image]


class SlidesInfo(Struct):
    aweme_details: list[SlidesData] = field(default_factory=list)
