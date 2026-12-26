"""Prepare local image assets for the HTML renderers."""

from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps

try:
    from pillow_heif import register_heif_opener

    register_heif_opener()
except ImportError:
    pass


@dataclass(frozen=True, slots=True)
class RenderImage:
    """An encoded image and its natural dimensions."""

    data: bytes
    width: int
    height: int


def read_image(path: Path, size: tuple[int, int]) -> RenderImage:
    """Normalize a downloaded image to a bounded, single-frame PNG.

    Args:
        path: Local media file.
        size: Maximum rendered width and height.

    Returns:
        Image bytes and dimensions suitable for a render resource.

    Raises:
        OSError: The file is unreadable or cannot be decoded.
        ValueError: The source is too large to decode.
    """
    try:
        image = Image.open(path)
    except Image.DecompressionBombError as error:
        raise ValueError("Image exceeds the pixel limit") from error
    with image:
        if image.width * image.height > 64_000_000:
            raise ValueError("Image exceeds the pixel limit")
        with ImageOps.exif_transpose(image) as frame, BytesIO() as buffer:
            frame.thumbnail(size, Image.Resampling.LANCZOS)
            with frame.convert("RGBA") as rgba:
                rgba.save(buffer, format="PNG", compress_level=1)
                return RenderImage(buffer.getvalue(), *rgba.size)
