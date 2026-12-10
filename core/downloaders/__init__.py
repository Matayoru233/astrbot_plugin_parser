"""Provide the downloaders available to parsers."""

from .aiohttp import AiohttpDownloader
from .base import BaseDownloader
from .curl_cffi import CurlCffiDownloader
from .metube import MetubeDownloader
from .ytdlp import YtDlpDownloader

__all__ = [
    "AiohttpDownloader",
    "BaseDownloader",
    "CurlCffiDownloader",
    "MetubeDownloader",
    "YtDlpDownloader",
]
