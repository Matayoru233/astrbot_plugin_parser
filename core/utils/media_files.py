"""Name cached media files and detect file extensions."""

from hashlib import md5
from mimetypes import guess_extension
from pathlib import Path
from urllib.parse import urlparse

from astrbot.core.utils import media_utils


def generate_file_name(url: str, default_suffix: str = "") -> str:
    """Generate a stable file name for a download.

    Args:
        url: Resource URL, including any query parameters.
        default_suffix: File suffix to use when the URL path has none.

    Returns:
        The hashed URL followed by the selected suffix.
    """
    suffix = Path(urlparse(url).path).suffix or default_suffix
    url_hash = md5(url.encode()).hexdigest()[:16]
    return f"{url_hash}{suffix}"


def detect_file_suffix(path: Path, *, content_type: str | None = None) -> str | None:
    """Infer a file extension from the payload header and HTTP metadata.

    Args:
        path: Local file to inspect.
        content_type: Content-Type supplied by the HTTP response, if available.

    Returns:
        A file extension with its leading dot, or None if the format is unknown.
    """
    try:
        with path.open("rb") as file:
            header = file.read(64)
    except OSError:
        header = b""

    if header.startswith(b"%PDF-"):
        return ".pdf"
    if header[4:12] == b"ftypM4A ":
        return ".m4a"

    mime = media_utils.detect_image_mime_type(header, default_mime_type=None)
    if mime is None:
        detect_audio = getattr(media_utils, "detect_audio_mime_type", None)
        if detect_audio is not None:
            audio_mime = detect_audio(header, default_mime_type="")
            # MP4 and Ogg containers can carry video as well as audio.
            if audio_mime not in {"", "audio/mp4", "audio/ogg"}:
                mime = audio_mime
        elif header[:4] == b"RIFF" and header[8:12] == b"WAVE":
            return ".wav"
        elif header.startswith(b"fLaC"):
            return ".flac"
        elif header.startswith(b"ID3"):
            return ".mp3"
        elif header.startswith(b"OggS") and b"OpusHead" in header:
            return ".opus"
    if mime is None:
        mime = (content_type or "").partition(";")[0].strip().lower()
    if mime in {"", "application/octet-stream", "binary/octet-stream"}:
        return None
    if mime == "audio/mp4":
        return ".m4a"
    return media_utils.MEDIA_MIME_EXTENSIONS.get(mime) or guess_extension(mime)
