import re
from types import SimpleNamespace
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
    SendGroup,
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
    F000 无损。匿名请求只能拿到免费曲的低音质，会员曲与无损需要 Cookie 里带绿钻账号。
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
        self.mycfg = self._resolve_cfg(config)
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

    # ---- 内容构造：媒体走下载器的惰性任务，请求头用下载器默认值（已去凭据）----

    def create_author(
        self,
        name: str,
        avatar_url: str | None = None,
        description: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> Author:
        avatar = (
            self.downloader.download(avatar_url, default_suffix=".jpg")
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
        suffix = "." + (name.rsplit(".", 1)[-1].lower() if name and "." in name else "mp3")
        # QQ 音乐 CDN 对匿名请求会限速；把平台请求头（含 Cookie/Referer）显式带上。
        source = self.downloader.download(
            url,
            default_suffix=suffix,
            headers=headers or None,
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
            self.downloader.download(cover_url, default_suffix=".jpg")
            if cover_url
            else None
        )
        return VideoContent(
            self.downloader.download(url, default_suffix=".mp4"),
            cover=cover,
            duration=duration,
        )

    # ---------------- 链接路由 ----------------

    @staticmethod
    def _resolve_cfg(config: PluginConfig):
        """取本平台配置；旧配置里还没有 qqmusic 项时给一份默认值。

        插件升级后旧配置文件不会自动补上新平台的条目，直接访问会抛 AttributeError
        并让整个插件起不来。这里降级为默认配置，用户在 WebUI 保存一次即可补上。
        """
        try:
            return config.parser.qqmusic
        except AttributeError:
            logger.warning(
                "[QQ音乐] 配置中缺少 qqmusic 项（旧配置未同步），暂用默认值运行；"
                "到 WebUI 保存一次插件配置即可补上"
            )
            return SimpleNamespace(
                name="qqmusic", enable=True, use_proxy=False, cookies="", quality="320"
            )

    @handle(
        "c6.y.qq.com/rsc",
        r"c6\.y\.qq\.com/rsc/fcgi-bin/fcg_pyq_play\.fcg\?(?:[^#]*&)?songmid=(?P<songmid>[A-Za-z0-9]+)",
    )
    async def _parse_play_card(self, searched: re.Match[str]):
        """QQ 群里的音乐卡片：链接是 fcg_pyq_play.fcg?songmid=...，并非分享短链。

        卡片里 songid 常为空，只有 songmid，因此直接按 songmid 取歌。
        """
        return await self._parse_song(searched.group("songmid"))

    @handle("c6.y.qq.com", r"c6\.y\.qq\.com/base/fcgi-bin/u\?__=(?P<key>[A-Za-z0-9]+)")
    async def _parse_short_link(self, searched: re.Match[str]):
        """分享短链：服务器 302 到 i2.y.qq.com 的移动页，单跳即可拿到目标。"""
        url = f"https://c6.y.qq.com/base/fcgi-bin/u?__={searched.group('key')}"
        return await self.parse_with_redirect(url, self.headers)

    @handle(
        "i2.y.qq.com",
        r"i2\.y\.qq\.com/[^#]*?(?:songmid=(?P<songmid>[A-Za-z0-9]+)|songid=(?P<songid>\d+)|vid=(?P<vid>[A-Za-z0-9]+))",
    )
    async def _parse_mobile_page(self, searched: re.Match[str]):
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
    async def _parse_old_mobile_page(self, searched: re.Match[str]):
        """旧版移动页：i.y.qq.com/v8/playsong.html?...

        二维码与短链跳转后常只带数字 songid（如 `songid=740258344`），
        没有 songmid，需要先用 songid 查回 mid。
        """
        return await self._parse_song(searched.group("songmid"), searched.group("songid"))

    @handle(
        "y.qq.com/n/ryqq",
        r"y\.qq\.com/n/ryqq(?:_v2)?/(?P<kind>songDetail|mv)/(?P<mid>[A-Za-z0-9]+)",
    )
    async def _parse_desktop_page(self, searched: re.Match[str]):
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
    ):
        # 短链与二维码跳转常只带数字 songid，先用它查回 songmid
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
        )
        title = f"{name} - {' / '.join(singers)}" if singers else name
        # 极端情况下歌名与歌手都为空，留一个 songmid 兜底，
        # 否则文件名会变成 ".mp3"，被清洗后成无后缀的 "mp3"
        title = title or songmid
        page_url = f"https://y.qq.com/n/ryqq/songDetail/{songmid}"

        audio_url, ext, quality_label = self._pick_audio(data, keys)
        actual_key = self._label_key(quality_label)
        if not audio_url:
            # 会员曲未登录 / Cookie 失效时 vkey 不签发地址，
            # 直接报错会被当成解析坏了，改为返回歌曲信息并说明原因
            return self.result(
                title=title,
                text=(
                    f"专辑：{album_name}\n\n"
                    "⚠️ 该歌曲暂无可用的播放地址（可能是会员曲，需在插件配置里填入已开通"
                    "绿钻的 Cookie；也可能是版权下架）"
                ),
                author=author,
                contents=[],
                url=page_url,
            )

        if dry_run:
            # 只问到歌名就返回：真正的下载等用户选完音质再开始
            return self._quality_prompt_result(title, author, page_url, songmid, songid)

        audio = self.create_audio_content(
            audio_url,
            duration=interval,
            headers=self.headers,
            name=f"{title}.{ext}",
        )
        return self.result(
            title=title,
            text=f"专辑：{album_name}\n音质：{quality_label}",
            author=author,
            # 歌曲不走卡片、也不补发标题与专辑文字，群里只留音频文件
            # （歌名已经在文件名上）
            send_groups=[
                SendGroup(contents=[audio], render_card=False, send_text=False)
            ],
            # 拿不到所选音质时先说一句（如非会员只能 128k）
            extra={
                "send_notice": downgrade_note(
                    self._requested_key(quality),
                    actual_key,
                    {key: label for key, (_, _, label) in self._QUALITY_PREFIX.items()},
                )
            },
            url=page_url,
        )

    # ---------------- MV ----------------

    async def _parse_mv(self, vid: str):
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
        author = self.create_author(author_name or "QQ音乐", avatar)

        video = self.create_video_content(
            video_url,
            cover_url=info.get("cover_pic") or None,
            duration=float(info.get("duration") or 0),
            headers=self.headers,
        )
        return self.result(
            title=title,
            author=author,
            contents=[video],
            timestamp=info.get("pubdate") or None,
            url=f"https://y.qq.com/n/ryqq/mv/{vid}",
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
        author: Any,
        page_url: str,
        songmid: str,
        songid: str | None,
    ):
        """返回一个「等待用户选音质」的结果，由主流程发提示并挂起。"""
        options = [
            (key, self._QUALITY_PREFIX[key][2])
            for key in ("128", "320", "flac", "hires")
        ]
        default = (self.mycfg.quality or "320").lower()
        if default not in {key for key, _ in options}:
            default = "320"
        return self.result(
            title=title,
            author=author,
            contents=[],
            url=page_url,
            extra={
                "quality_prompt": {
                    "title": title,
                    "options": options,
                    "default": default,
                    # dry_run=False：选完音质必须真正下载，不能再走询问分支
                    "rebuild": lambda q: self._parse_song(
                        songmid, songid, quality=q, dry_run=False
                    ),
                }
            },
        )

    async def _songmid_from_id(self, songid: str | None) -> str:
        """用数字 songid 查回 songmid。

        二维码 / 短链跳转后的页面常常只给 `songid=740258344`，
        而 vkey 接口要的是字母数字的 songmid，这里先换一次。
        """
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
            raise ParseException(f"QQ音乐：未找到该歌曲（songid={songid}），可能已下架")
        return mid

    @staticmethod
    def _mv_author(info: dict[str, Any]) -> tuple[str, str | None]:
        """MV 作者与头像：歌手 → 相关歌手 → 上传者，逐级兜底。

        部分官方/热播 MV 的 singers 是空的，作者挂在 uploader_nick 上；
        歌手条目也可能只有 pic_mid 没有 picurl，需要自己拼头像地址。
        """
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
        """按候选顺序取第一个有 purl 的音质，返回 (直链, 后缀, 展示名)。

        接口返回的 midurlinfo 里带 filename（如 F000<mid>.flac），优先按前缀显式匹配；
        老版本或异常响应没有 filename 时，才退回「按下标对应请求顺序」的旧逻辑。
        """
        play = (data.get("playUrl") or {}).get("data") or {}
        sips = [sip for sip in play.get("sip") or [] if isinstance(sip, str)]
        if not sips:
            return "", "mp3", ""
        base = next((sip for sip in sips if sip.startswith("https://")), sips[0])
        items = [item for item in (play.get("midurlinfo") or []) if isinstance(item, dict)]

        for key in keys:
            prefix, ext, label = self._QUALITY_PREFIX[key]
            for item in items:
                filename = item.get("filename") or ""
                purl = item.get("purl") or ""
                if purl and filename.startswith(prefix):
                    return f"{base}{purl}", ext, label

        # 兜底：没有任何带 filename 的命中时，按请求顺序对应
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
        """从 Cookie 里取 uin。

        网页端复制出来的 uin 常写成 `o0811988956`（带字母 o 与前导零），
        微信登录的还会是 `p_uin=o0811988956`，都要能认出来；
        认不出会退回 "0"，服务端就按匿名账号签发 vkey。
        """
        matched = re.search(r"(?:^|;\s*)(?:p_)?uin=o?0*(\d+)", cookies_str or "")
        return matched.group(1) if matched else "0"

    def _singer_avatar(self, track: dict[str, Any]) -> str | None:
        singers = track.get("singer") or []
        mid = (singers[0] or {}).get("mid") if singers else ""
        return f"https://y.qq.com/music/photo_new/T001R300x300M000{mid}.jpg" if mid else None
