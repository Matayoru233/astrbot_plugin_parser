"""Package local media for playback."""

import asyncio
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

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
    # 不允许 ffmpeg 直接写最终文件：失败会留下半截文件，下一次看起来像已完成。
    temp_output = output.with_name(
        f".{output.stem}_{uuid4().hex}.part{output.suffix}"
    )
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
        str(temp_output),
        stdout=asyncio.subprocess.DEVNULL,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        _, stderr = await process.communicate()
    except asyncio.CancelledError:
        with suppress(ProcessLookupError):
            process.kill()
        await process.communicate()
        temp_output.unlink(missing_ok=True)
        raise
    if process.returncode != 0 or not temp_output.is_file():
        details = stderr[:500].decode(errors="replace").strip()
        temp_output.unlink(missing_ok=True)
        raise RuntimeError(f"FFmpeg could not write {output.name}: {details}")
    await asyncio.to_thread(temp_output.replace, output)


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
    # 保留原缓存文件：并发发送同一个视频时，另一个任务可能还在读它；
    # 直接删除会让它转码失败。缓存由 temp_dir 统一清理。
    return out_path
