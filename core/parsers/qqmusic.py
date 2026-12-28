"""QQ 音乐解析器：单曲与 MV。"""

import re
from typing import Any, ClassVar

from aiohttp import ClientError

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    AudioContent,
    Author,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ..quality_prompt import downgrade_note
from ..utils.cookie import CookieJar
from .base import BaseParser, handle


class QQMusicParser(BaseParser):
    """QQ 音乐解析器：单曲与 MV。

    QQ 音乐所有数据都从一个接口出：POST u.y.qq.com/cgi-bin/musicu.fcg，
    按 key 挂不同模块，一次请求可同时取歌曲信息、播放地址、歌词与 MV 地址。

    播放地址由 vkey 服务签发，按「文件名前缀」协商音质：M500 标准 / M800 高品质 /
    F000 无损 / AI00 母带。匿名请求只能拿到免费曲的低音质，会员曲与无损需要 Cookie 里带绿钻账号。
    """

    platform: ClassVar[Platform] = Platform(name="qqmusic", display_name="QQ音乐")

    _API_URL = "https://u.y.qq.com/cgi-bin/musicu.fcg"
    _DESKTOP_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )

    _QUALITY_PREFIX: ClassVar[dict[str, tuple[str, str, str]]] = {
        "128": ("M500", "mp3", "标准 128k"),
        "320": ("M800", "mp3", "高品质 320k"),
        "flac": ("F000", "flac", "无损 FLAC"),
        # 母带（Hi-Res）：实测约 6Mbps，单曲 140MB 以上，很吃流量与上传时间
        "hires": ("AI00", "flac", "母带 Hi-Res"),
    }
    """音质 -> (文件名前缀, 后缀, 展示名)"""

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.mycfg = config.parser.qqmusic
        self.headers = COMMON_HEADER.copy()
        self.headers.update(
            {
                "User-Agent": self._DESKTOP_UA,
                "Referer": "https://y.qq.com/",
                "Origin": "https://y.qq.com",
                "Accept": "application/json, text/plain, */*",
            }
        )
        self.cookiejar = CookieJar(config, self.mycfg, domain="qq.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
        # 带 Cookie 时必须用真实 uin 请求 vkey，否则服务端仍按匿名签发
        self.uin = self._extract_uin(self.cookiejar.cookies_str)
        self.has_cookie = bool(self.cookiejar.cookies_str)
        if self.has_cookie and self.uin == "0":
            logger.warning(
                "[QQ音乐] Cookie 里没有 uin 字段，vkey 会按匿名账号签发，"
                "会员曲将拿不到播放地址；请复制完整 Cookie（应包含 uin=...）"
            )
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)

    def _sync_cookie_state(self) -> None:
        """Refresh headers and account fields after WebUI credentials change."""
        cookies = self.cookiejar.cookies_str
        if cookies:
            self.headers["cookie"] = cookies
        else:
            self.headers.pop("cookie", None)
        self.uin = self._extract_uin(cookies)
        self.has_cookie = bool(cookies)

    # ---- 内容构造 ----

    def create_author(
        self,
        name: str,
        avatar_url: str | None = None,
        description: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Author:
        avatar = (
            self.downloader.download(
                avatar_url,
                default_suffix=".jpg",
                headers=headers or None,
                allow_sensitive=True,
            )
            if avatar_url
            else None
        )
        return Author(name=name, avatar=avatar, description=description or "")

    def create_audio_content(
        self,
        url: str,
        duration: float = 0.0,
        headers: dict[str, str] | None = None,
        name: str | None = None,
    ) -> AudioContent:
        suffix = "." + (
            name.rsplit(".", 1)[-1].lower() if name and "." in name else "mp3"
        )
        # QQ 音乐 CDN 对匿名请求会限速，必须带上平台请求头（含 Cookie/Referer）。
        source = self.downloader.download(
            url,
            default_suffix=suffix,
            download_filename=name or "",
            headers=headers or None,
            allow_sensitive=True,
        )
        return AudioContent(
            source,
            duration=duration,
            title=name or "",
        )

    def create_video_content(
        self,
        url: str,
        cover_url: str | None = None,
        duration: float = 0.0,
        headers: dict[str, str] | None = None,
    ) -> VideoContent:
        cover = (
            self.downloader.download(
                cover_url,
                default_suffix=".jpg",
                headers=headers or None,
                allow_sensitive=True,
            )
            if cover_url
            else None
        )
        return VideoContent(
            self.downloader.download(
                url,
                default_suffix=".mp4",
                headers=headers or None,
                allow_sensitive=True,
            ),
            cover=cover,
            duration=duration,
        )

    # ---------------- 链接路由 ----------------

    @handle(
        "c6.y.qq.com/rsc",
        r"c6\.y\.qq\.com/rsc/fcgi-bin/fcg_pyq_play\.fcg\?(?:[^#]*&)?songmid=(?P<songmid>[A-Za-z0-9]+)",
    )
    async def _parse_play_card(self, searched: re.Match[str]) -> Post:
        """QQ 群里的音乐卡片：链接是 fcg_pyq_play.fcg?songmid=...，并非分享短链。"""
        return await self._parse_song(searched.group("songmid"))

    @handle("c6.y.qq.com", r"c6\.y\.qq\.com/base/fcgi-bin/u\?__=(?P<key>[A-Za-z0-9]+)")
    async def _parse_short_link(self, searched: re.Match[str]) -> Post:
        """分享短链：服务器 302 到 i2.y.qq.com 的移动页，单跳即可拿到目标。"""
        self._sync_cookie_state()
        url = f"https://c6.y.qq.com/base/fcgi-bin/u?__={searched.group('key')}"
        return await self.parse_with_redirect(url, self.headers)

    @handle(
        "i2.y.qq.com",
        r"i2\.y\.qq\.com/[^#]*?(?:songmid=(?P<songmid>[A-Za-z0-9]+)|songid=(?P<songid>\d+)|vid=(?P<vid>[A-Za-z0-9]+))",
    )
    async def _parse_mobile_page(self, searched: re.Match[str]) -> Post:
        """移动端分享页：playsong/index.html?songmid=... / ?songid=... 或 mv.html?vid=..."""
        songmid = searched.group("songmid")
        songid = searched.group("songid")
        if songmid or songid:
            return await self._parse_song(songmid, songid)
        return await self._parse_mv(searched.group("vid"))

    @handle(
        "i.y.qq.com",
        r"i\.y\.qq\.com/[^#]*?(?:songmid=(?P<songmid>[A-Za-z0-9]+)|songid=(?P<songid>\d+))",
    )
    async def _parse_old_mobile_page(self, searched: re.Match[str]) -> Post:
        """旧版移动页：i.y.qq.com/v8/playsong.html?..."""
        return await self._parse_song(
            searched.group("songmid"), searched.group("songid")
        )

    @handle(
        "y.qq.com/n/ryqq",
        r"y\.qq\.com/n/ryqq(?:_v2)?/(?P<kind>songDetail|mv)/(?P<mid>[A-Za-z0-9]+)",
    )
    async def _parse_desktop_page(self, searched: re.Match[str]) -> Post:
        """桌面页：songDetail/{songmid} 与 mv/{vid}，现多为 ryqq_v2 路径。"""
        if searched.group("kind") == "mv":
            return await self._parse_mv(searched.group("mid"))
        return await self._parse_song(searched.group("mid"))

    # ---------------- 单曲 ----------------

    async def _parse_song(
        self,
        songmid: str | None = None,
        songid: str | None = None,
        quality: str | None = None,
        dry_run: bool | None = None,
    ) -> Post:
        if not songmid:
            songmid = await self._songmid_from_id(songid)
        if dry_run is None:
            dry_run = self._should_ask()
        keys, filenames = self._audio_candidates(songmid, quality)
        data = await self._post(
            {
                "comm": self._comm(),
                "songinfo": {
                    "module": "music.pf_song_detail_svr",
                    "method": "get_song_detail_yqq",
                    "param": {"song_mid": songmid, "song_id": 0},
                },
                "playUrl": {
                    "module": "vkey.GetVkeyServer",
                    "method": "CgiGetVkey",
                    "param": {
                        "guid": "10000",
                        "songmid": [songmid] * len(filenames),
                        "songtype": [0] * len(filenames),
                        "uin": self.uin,
                        "loginflag": 1,
                        "platform": "20",
                        "filename": filenames,
                    },
                },
            }
        )

        track = (
            ((data.get("songinfo") or {}).get("data") or {}).get("track_info") or {}
        )
        if not track:
            raise ParseException("QQ音乐：未获取到歌曲信息，可能已下架或链接失效")

        name = track.get("name") or ""
        singers = [
            singer.get("name")
            for singer in track.get("singer") or []
            if singer.get("name")
        ]
        album = track.get("album") or {}
        album_name = album.get("name") or ""
        interval = int(track.get("interval") or 0)

        author = self.create_author(
            " / ".join(singers) or "QQ音乐",
            self._singer_avatar(track),
            headers=self.headers,
        )
        title = f"{name} - {' / '.join(singers)}" if singers else name
        title = title or songmid
        page_url = f"https://y.qq.com/n/ryqq/songDetail/{songmid}"

        audio_url, ext, quality_label = self._pick_audio(data, keys)
        actual_key = self._label_key(quality_label)
        if not audio_url:
            return Post(
                self.platform,
                source_id=songmid,
                url=page_url,
                title=title,
                author=author,
                contents=[
                    TextContent(
                        f"专辑：{album_name}\n\n"
                        "⚠️ 该歌曲暂无可用的播放地址（可能是会员曲，需在插件配置里填入已开通"
                        "绿钻的 Cookie；也可能是版权下架）"
                    )
                ],
            )

        if dry_run:
            return self._quality_prompt_result(title, author, page_url, songmid, songid)

        audio = self.create_audio_content(
            audio_url,
            duration=interval,
            headers=self.headers,
            name=f"{title}.{ext}",
        )
        notice = downgrade_note(
            self._requested_key(quality),
            actual_key,
            {key: label for key, (_, _, label) in self._QUALITY_PREFIX.items()},
        )
        return Post(
            self.platform,
            source_id=songmid,
            url=page_url,
            title=title,
            summary=f"专辑：{album_name}\n音质：{quality_label}",
            author=author,
            contents=[audio],
            extra={
                "audio_only": True,
                "send_notice": notice,
            },
        )

    # ---------------- MV ----------------

    async def _parse_mv(self, vid: str) -> Post:
        data = await self._post(
            {
                "comm": {"ct": 24, "cv": 0, "uin": self.uin},
                "mvInfo": {
                    "module": "video.VideoDataServer",
                    "method": "get_video_info_batch",
                    "param": {
                        "vidlist": [vid],
                        "required": [
                            "vid",
                            "name",
                            "cover_pic",
                            "duration",
                            "singers",
                            "related_singers",
                            "uploader_nick",
                            "uploader_headurl",
                            "pubdate",
                        ],
                    },
                },
                "mvUrl": {
                    "module": "gosrf.Stream.MvUrlProxy",
                    "method": "GetMvUrls",
                    "param": {"vids": [vid], "request_typet": 10001},
                },
            }
        )

        info = (((data.get("mvInfo") or {}).get("data") or {}).get(vid)) or {}
        if not info:
            raise ParseException("QQ音乐：未获取到 MV 信息，可能已下架或链接失效")

        streams = (((data.get("mvUrl") or {}).get("data") or {}).get(vid)) or {}
        video_url = self._pick_mv_url(streams)
        if not video_url:
            raise ParseException("QQ音乐：未获取到可用的 MV 地址（可能仅会员可看）")

        author_name, avatar = self._mv_author(info)
        title = info.get("name") or "QQ音乐 MV"
        if not author_name:
            logger.debug(
                f"[QQ音乐] MV {vid} 未取到作者；返回字段={sorted(info.keys())} "
                f"singers={info.get('singers')!r} "
                f"related_singers={info.get('related_singers')!r} "
                f"uploader_nick={info.get('uploader_nick')!r}"
            )
        author = self.create_author(
            author_name or "QQ音乐", avatar, headers=self.headers
        )

        video = self.create_video_content(
            video_url,
            cover_url=info.get("cover_pic") or None,
            duration=float(info.get("duration") or 0),
            headers=self.headers,
        )
        return Post(
            self.platform,
            source_id=vid,
            url=f"https://y.qq.com/n/ryqq/mv/{vid}",
            title=title,
            author=author,
            contents=[video],
            timestamp=info.get("pubdate") or None,
        )

    # ---------------- 内部工具 ----------------

    def _should_ask(self) -> bool:
        """配置项缺省时按开启处理；旧配置里没有 ask_quality 也走询问。"""
        return getattr(self.mycfg, "ask_quality", True) is not False

    def _requested_key(self, quality: str | None) -> str:
        """这次「想要的音质」——用户选的那档，或配置里的默认档。"""
        key = (quality or self.mycfg.quality or "320").lower()
        return key if key in self._QUALITY_PREFIX else "320"

    @classmethod
    def _label_key(cls, label: str) -> str | None:
        """展示名反查音质 key；取不到时返回 None。"""
        return next(
            (key for key, (_, _, text) in cls._QUALITY_PREFIX.items() if text == label),
            None,
        )

    def _quality_prompt_result(
        self,
        title: str,
        author: Author,
        page_url: str,
        songmid: str,
        songid: str | None,
    ) -> Post:
        """返回一个「等待用户选音质」的结果，由主流程发提示并挂起。"""
        options = [
            (key, self._QUALITY_PREFIX[key][2])
            for key in ("128", "320", "flac", "hires")
        ]
        default = (self.mycfg.quality or "320").lower()
        if default not in {key for key, _ in options}:
            default = "320"
        return Post(
            self.platform,
            source_id=songmid,
            url=page_url,
            title=title,
            author=author,
            contents=[],
            extra={
                "quality_prompt": {
                    "title": title,
                    "options": options,
                    "default": default,
                    "rebuild": lambda q: self._parse_song(
                        songmid, songid, quality=q, dry_run=False
                    ),
                }
            },
        )

    async def _songmid_from_id(self, songid: str | None) -> str:
        """用数字 songid 查回 songmid。"""
        if not songid:
            raise ParseException("QQ音乐：链接里没有找到歌曲标识")
        data = await self._post(
            {
                "comm": self._comm(),
                "songinfo": {
                    "module": "music.pf_song_detail_svr",
                    "method": "get_song_detail_yqq",
                    "param": {"song_mid": "", "song_id": int(songid)},
                },
            }
        )
        track = (
            ((data.get("songinfo") or {}).get("data") or {}).get("track_info") or {}
        )
        mid = track.get("mid") or ""
        if not mid:
            raise ParseException(
                f"QQ音乐：未找到该歌曲（songid={songid}），可能已下架"
            )
        return mid

    @staticmethod
    def _mv_author(info: dict[str, Any]) -> tuple[str, str | None]:
        """MV 作者与头像：歌手 → 相关歌手 → 上传者，逐级兜底。"""
        names: list[str] = []
        avatar: str | None = None
        for key in ("singers", "related_singers"):
            for singer in info.get(key) or []:
                if not isinstance(singer, dict):
                    continue
                if (name := singer.get("name")) and name not in names:
                    names.append(name)
                if not avatar:
                    avatar = singer.get("picurl") or None
                    if not avatar:
                        mid = singer.get("pic_mid") or singer.get("mid")
                        if mid:
                            avatar = (
                                f"https://y.qq.com/music/photo_new/"
                                f"T001R300x300M000{mid}.jpg"
                            )
        if not avatar:
            avatar = info.get("uploader_headurl") or None
        if names:
            return " / ".join(names), avatar
        uploader = info.get("uploader_nick")
        if uploader:
            return str(uploader), avatar
        return "", avatar

    def _comm(self) -> dict[str, Any]:
        return {
            "cv": 4747474,
            "ct": 24,
            "format": "json",
            "inCharset": "utf-8",
            "outCharset": "utf-8",
            "notice": 0,
            "platform": "yqq.json",
            "needNewCode": 1,
            "uin": self.uin,
        }

    async def _post(self, payload: dict[str, Any]) -> dict[str, Any]:
        self._sync_cookie_state()
        async with self.session.post(
            self._API_URL, json=payload, headers=self.headers
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"[QQ音乐] 接口请求失败 HTTP {resp.status}")
            return await resp.json(content_type=None)

    def _audio_candidates(
        self, songmid: str, quality: str | None = None
    ) -> tuple[list[str], list[str]]:
        """按音质生成候选，逐级降级（无损拿不到就退高品质，再退标准）。"""
        preferred = (quality or self.mycfg.quality or "320").lower()
        order = {
            "hires": ["hires", "flac", "320", "128"],
            "flac": ["flac", "320", "128"],
            "320": ["320", "128"],
            "128": ["128"],
        }.get(preferred, ["320", "128"])
        filenames = [
            f"{self._QUALITY_PREFIX[key][0]}{songmid}{songmid}.{self._QUALITY_PREFIX[key][1]}"
            for key in order
        ]
        return order, filenames

    def _pick_audio(
        self, data: dict[str, Any], keys: list[str]
    ) -> tuple[str, str, str]:
        """按候选顺序取第一个有 purl 的音质，返回 (直链, 后缀, 展示名)。"""
        play = (data.get("playUrl") or {}).get("data") or {}
        sips = [sip for sip in play.get("sip") or [] if isinstance(sip, str)]
        if not sips:
            return "", "mp3", ""
        base = next((sip for sip in sips if sip.startswith("https://")), sips[0])
        items = [
            item for item in (play.get("midurlinfo") or []) if isinstance(item, dict)
        ]

        for key in keys:
            prefix, ext, label = self._QUALITY_PREFIX[key]
            for item in items:
                filename = item.get("filename") or ""
                purl = item.get("purl") or ""
                if purl and filename.startswith(prefix):
                    return f"{base}{purl}", ext, label

        for key, item in zip(keys, items):
            purl = item.get("purl") or ""
            if purl and not item.get("filename"):
                _, ext, label = self._QUALITY_PREFIX[key]
                return f"{base}{purl}", ext, label
        return "", "mp3", ""

    def _pick_mv_url(self, streams: dict[str, Any]) -> str:
        """取最大且不超过资源体积上限的一档 mp4；都超限时退回最小的一档。"""
        candidates: list[tuple[int, str]] = []
        for item in streams.get("mp4") or []:
            if not isinstance(item, dict) or item.get("code") not in (0, None):
                continue
            urls = item.get("freeflow_url") or item.get("url") or []
            if isinstance(urls, str):
                urls = [urls]
            url = next(
                (u for u in urls if isinstance(u, str) and u.startswith("http")), ""
            )
            if not url and item.get("cn") and isinstance(urls, list) and urls:
                url = f"{urls[0]}{item['cn']}"
            if url:
                candidates.append((int(item.get("fileSize") or 0), url))

        if not candidates:
            return ""
        candidates.sort(key=lambda pair: pair[0])
        limit = getattr(self.cfg, "max_size", 0) or 0
        if limit:
            for size, url in reversed(candidates):
                if size <= limit:
                    return url
        return candidates[0][1]

    @staticmethod
    def _extract_uin(cookies_str: str) -> str:
        """从 Cookie 里取 uin。"""
        matched = re.search(r"(?:^|;\s*)(?:p_)?uin=o?0*(\d+)", cookies_str or "")
        return matched.group(1) if matched else "0"

    def _singer_avatar(self, track: dict[str, Any]) -> str | None:
        singers = track.get("singer") or []
        mid = (singers[0] or {}).get("mid") if singers else ""
        return (
            f"https://y.qq.com/music/photo_new/T001R300x300M000{mid}.jpg"
            if mid
            else None
        )
