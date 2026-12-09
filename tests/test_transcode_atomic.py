"""FFmpeg 输出必须原子落盘，失败不能留下半截文件。"""

import asyncio
from unittest.mock import AsyncMock

import pytest

from data.plugins.astrbot_plugin_parser.core.downloaders.aiohttp import _merge_av
from data.plugins.astrbot_plugin_parser.core.utils import transcode as transcode_module
from data.plugins.astrbot_plugin_parser.core.utils.transcode import (
    transcode_video_audio_to_lc,
    write_mp4_with_aac_lc,
)


class FailedProcess:
    returncode = 1

    async def communicate(self):
        return b"", b"ffmpeg failed"


@pytest.mark.asyncio
async def test_transcode_failure_keeps_previous_output(
    monkeypatch, tmp_path
):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")
    output = tmp_path / "output.mp4"
    output.write_bytes(b"previous")
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=FailedProcess())
    )

    with pytest.raises(RuntimeError):
        await write_mp4_with_aac_lc(source, output)

    assert output.read_bytes() == b"previous"
    assert not list(tmp_path.glob(".*.part*"))


@pytest.mark.asyncio
async def test_merge_failure_leaves_no_bad_video(monkeypatch, tmp_path):
    video = tmp_path / "video.mp4"
    audio = tmp_path / "audio.m4a"
    video.write_bytes(b"video")
    audio.write_bytes(b"audio")
    output = tmp_path / "merged.mp4"
    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=FailedProcess())
    )

    with pytest.raises(RuntimeError):
        await _merge_av(v_path=video, a_path=audio, output_path=output)

    assert not output.exists()
    assert not list(tmp_path.glob(".*.part*"))


@pytest.mark.asyncio
async def test_transcode_keeps_source_cache(monkeypatch, tmp_path):
    source = tmp_path / "source.mp4"
    source.write_bytes(b"source")

    class Probe:
        async def communicate(self):
            return b"HE-AAC\n", b""

    async def fake_write(source_path, output_path):
        output_path.write_bytes(b"converted")

    monkeypatch.setattr(
        asyncio, "create_subprocess_exec", AsyncMock(return_value=Probe())
    )
    monkeypatch.setattr(transcode_module, "write_mp4_with_aac_lc", fake_write)

    result = await transcode_video_audio_to_lc(source)

    assert result == tmp_path / "source_lc.mp4"
    assert source.exists()
    assert result.read_bytes() == b"converted"
