"""Package local media for playback."""

import asyncio
from contextlib import suppress
from pathlib import Path

from astrbot.api import logger


async def write_mp4_with_aac_lc(
    source: Path, output: Path, *, stream_maps: tuple[str, ...] = ()
) -> None:
    """Write an MP4 with the original video encoding and AAC-LC audio.

    Args:
        source: Local media file to convert.
        output: Destination MP4 path.
        stream_maps: Explicit FFmpeg stream selectors, or empty for automatic selection.

    Raises:
        OSError: FFmpeg could not be started.
        RuntimeError: FFmpeg could not write the MP4.
    """
    map_args = [arg for stream in stream_maps for arg in ("-map", stream)]
    process = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-nostdin",
        "-y",
        "-v",
        "error",
        "-i",
        str(source),
        *map_args,
        "-c:v",
        "copy",
        "-c:a",
        "aac",
        "-profile:a",
        "aac_low",
        "-movflags",
        "+faststart",
        str(output),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        raise
    if process.returncode != 0 or not output.is_file():
        details = stderr[:500].decode(errors="replace").strip()
        raise RuntimeError(f"FFmpeg could not write {output.name}: {details}")


async def transcode_video_audio_to_lc(path: Path) -> Path:
    """Convert a video's audio to AAC-LC for playback on QQ and similar platforms.

    Args:
        path: Local video file to probe and, if needed, transcode.

    Returns:
        The transcoded file path, or the original path when conversion is skipped
        or fails.
    """
    try:
        probe = await asyncio.create_subprocess_exec(
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=profile",
            "-of",
            "default=nw=1:nk=1",
            str(path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        out, _ = await probe.communicate()
        profile = (out or b"").decode(errors="ignore").strip()
    except Exception as e:
        logger.warning(f"Skipping audio conversion because ffprobe failed: {e}")
        return path

    if not profile or profile.lower() in ("lc", "aac_lc", "aac lc"):
        return path

    out_path = path.with_name(f"{path.stem}_lc.mp4")
    try:
        await write_mp4_with_aac_lc(path, out_path)
    except Exception as exc:
        logger.warning(
            f"Audio conversion failed for profile {profile}, using the original file: {exc}"
        )
        return path

    logger.info(
        f"Converted audio from {profile} to AAC-LC: {out_path.name} "
        f"({out_path.stat().st_size} bytes)"
    )
    try:
        await asyncio.to_thread(path.unlink, missing_ok=True)
    except OSError as exc:
        logger.warning(f"Failed to remove {path}: {exc}")
    return out_path
