"""Provide the media downloaders available to parsers."""

from .aiohttp import AiohttpDownloader
from .curl_cffi import CurlCffiDownloader
from .metube import MetubeDownloader
from .ytdlp import YtDlpDownloader

__all__ = [
    "AiohttpDownloader",
    "CurlCffiDownloader",
    "MetubeDownloader",
    "YtDlpDownloader",
]
