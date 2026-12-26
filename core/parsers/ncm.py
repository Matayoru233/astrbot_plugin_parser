import json
import re
from html import unescape as unquote
from re import Match
from typing import Any, ClassVar
from urllib.parse import parse_qs, urlparse

from aiohttp import ClientError

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader
from ..exception import ParseException
from ..models import (
    AudioContent,
    Author,
    ImageContent,
    Platform,
    SendGroup,
    VideoContent,
)
from ..quality_prompt import downgrade_note
from ..utils.cookie import CookieJar
from .base import BaseParser, handle


class NCMParser(BaseParser):
    """网易云音乐解析器"""

    platform: ClassVar[Platform] = Platform(name="ncm", display_name="网易云")

    _DESKTOP_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    )
    """桌面 UA：笔记 / Mlog 页面只有桌面端才下发内嵌数据"""

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.headers.update(
            {
                "Referer": "https://music.163.com",
                # 网易云按 Accept 头决定响应的 Content-Type：
                # 缺少 Accept 时返回 text/plain（内容其实是 JSON），
                # aiohttp 的 resp.json() 会因类型不匹配直接报错。
                "Accept": "application/json, text/plain, */*",
            }
        )
        self.mycfg = config.parser.ncm
        self.cookiejar = CookieJar(config, self.mycfg, domain="music.163.com")
        if self.cookiejar.cookies_str:
            self.headers["cookie"] = self.cookiejar.cookies_str
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self._song_details: dict[str, dict[str, Any]] = {}
        """Song metadata, so choosing a quality does not fetch it again."""

    _DETAIL_CACHE_LIMIT = 16

    def _remember_song(self, song_id: str, song: dict[str, Any]) -> None:
        self._song_details[song_id] = song
        while len(self._song_details) > self._DETAIL_CACHE_LIMIT:
            self._song_details.pop(next(iter(self._song_details)))

    # ---- 内容构造：媒体走下载器的惰性任务，请求头用下载器默认值（已去凭据）----

    def create_author(
        self,
        name: str,
        avatar_url: str | None = None,
        description: str | None = None,
    ) -> Author:
        avatar = (
            self.downloader.download(avatar_url, default_suffix=".jpg")
            if avatar_url
            else None
        )
        return Author(name=name, avatar=avatar, description=description or "")

    def create_image_contents(self, image_urls: list[str]) -> list[ImageContent]:
        return [
            ImageContent(self.downloader.download(url, default_suffix=".jpg"))
            for url in image_urls
        ]

    def create_video_content(
        self,
        url: str,
        cover_url: str | None = None,
        duration: float = 0.0,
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

    def create_audio_content(
        self,
        url: str,
        duration: float = 0.0,
        name: str | None = None,
    ) -> AudioContent:
        suffix = "." + (name.rsplit(".", 1)[-1].lower() if name and "." in name else "mp3")
        return AudioContent(
            self.downloader.download(url, default_suffix=suffix),
            duration=duration,
            title=name or "",
        )

    @handle("163cn.tv", r"163cn\.tv/(?P<short_key>\w+)")
    async def _parse_short(self, searched: Match[str]):
        short_url = f"https://163cn.tv/{searched.group('short_key')}"
        # 让框架跟随 302 后再走通用解析
        return await self.parse_with_redirect(short_url)

    # 注意：分享链接常带 userid 参数（如 ?id=507114533&userid=484905465），
    # 正则必须用 [?&]id= 精确锚定参数名，否则 .*id= 会贪婪匹配到 userid
    @handle(
        "y.music.163.com",
        r"y\.music\.163\.com/m/song\?(?:[^#]*&)?id=(?P<song_id>\d+)",
    )
    @handle(
        "music.163.com",
        # 网页版分享有时是 /song?id=xxx（无 #/），也有 /m/song 的移动页，
        # 与旧版 /#/song 一起覆盖，避免整条链接匹配不上被静默丢弃
        r"music\.163\.com/(?:#/|m/)?song\?(?:[^#]*&)?id=(?P<song_id>\d+)",
    )
    async def _parse_song(self, searched: Match[str]):
        return await self._parse_song_by_id(searched.group("song_id"))

    async def _parse_song_by_id(
        self,
        song_id: str,
        quality: str | None = None,
        dry_run: bool | None = None,
    ):
        if dry_run is None:
            # 旧配置里没有 ask_quality 字段时按开启处理
            dry_run = getattr(self.mycfg, "ask_quality", True) is not False
        # 1. 取歌曲元数据；选完音质重建时直接复用，不再查一次
        song = self._song_details.get(song_id)
        if song is None:
            detail_url = (
                "https://music.163.com/api/song/detail/"
                f"?id={song_id}&ids=[{song_id}]"
            )
            async with self.session.get(detail_url, headers=self.headers) as resp:
                if resp.status >= 400:
                    raise ClientError(f"[NCM] 获取歌曲信息失败 HTTP {resp.status}")
                detail_json = await resp.json(content_type=None)
            songs = detail_json.get("songs") or []
            if not songs:
                raise ClientError(
                    f"[NCM] 未获取到歌曲信息（id={song_id}），可能已下架或不支持"
                )
            song = songs[0]
            self._remember_song(song_id, song)

        title = song.get("name", "")
        aliases = song.get("alias") or []
        sub_title = aliases[0] if aliases else ""  # 别名
        album_name = song.get("album", {}).get("name", "")
        duration_ms = song.get("duration", 0)

        # 作者信息
        ar_list = song.get("artists", [])
        author_name = " / ".join(ar.get("name", "") for ar in ar_list)
        author_avatar = ar_list[0].get("img1v1Url", "") if ar_list else ""

        # 2. 组装作者与标题
        author = self.create_author(author_name, author_avatar)
        display_title = f"{title}{'（' + sub_title + '）' if sub_title else ''}"

        if dry_run:
            # 先问音质，不依赖这首歌当前是否拿得到播放地址；
            # 选完音质后（dry_run=False）再取地址，取不到再提示
            return self._quality_prompt_result(display_title, author, song_id)

        # 3. 取播放地址：按配置音质逐级降级（无损 → 320 → 128）
        audio_url, quality_label, actual_key = "", "", ""
        for key in self._quality_chain(quality):
            br, label = self._QUALITY_BR[key]
            url = (
                "https://music.163.com/api/song/enhance/player/url"
                f"?ids=[{song_id}]&br={br}"
            )
            async with self.session.get(url, headers=self.headers) as resp:
                if resp.status >= 400:
                    raise ClientError(f"[NCM] 获取播放地址失败 HTTP {resp.status}")
                play_json = await resp.json(content_type=None)
            play_items = play_json.get("data") or []
            play_info = play_items[0] if play_items else {}
            if play_info.get("url"):
                audio_url, quality_label, actual_key = play_info["url"], label, key
                break

        if not audio_url:
            # 没有播放地址通常是 VIP 独占或版权下架，
            # 直接报错会让用户以为解析坏了，改为返回歌曲信息并说明原因
            return self.result(
                title=display_title,
                text=(
                    f"专辑：{album_name}\n\n"
                    "⚠️ 该歌曲暂无可用的播放地址（可能需要 VIP 或受版权限制）"
                ),
                author=author,
                contents=[],
                url=f"https://music.163.com/#/song?id={song_id}",
            )

        # 用 AudioContent 而不是 VideoContent：
        # 后者会被送去做「视频音频流转 AAC-LC」的处理，
        # 结果是一个只有音频流的 mp4，客户端会当成黑屏视频播放且时长异常。
        # 下载后的临时文件名是随机串，这里带上歌曲名，发送时显示为正常文件名。
        # 后缀按实际返回的音频格式拼，避免 flac/m4a 被强行标成 .mp3 无法识别。
        audio_ext = self._audio_ext_from_url(audio_url)
        audio = self.create_audio_content(
            audio_url,
            duration=duration_ms // 1000,
            name=f"{display_title}.{audio_ext}",
        )

        # 4. 返回
        return self.result(
            title=display_title,
            text=f"专辑：{album_name}\n音质：{quality_label}",
            author=author,
            # 歌曲直接发音频：不渲染卡片，也不补发歌名/专辑文字，
            # 群里只要那个文件（歌名已经写在文件名上）
            send_groups=[
                SendGroup(contents=[audio], render_card=False, send_text=False)
            ],
            # 拿不到所选音质时先说明一句，别让人以为选择没生效
            extra={
                "send_notice": downgrade_note(
                    self._requested_key(quality),
                    actual_key,
                    {key: label for key, (_, label) in self._QUALITY_BR.items()},
                )
            },
            timestamp=None,
            url=f"https://music.163.com/#/song?id={song_id}",
        )

    _QUALITY_BR: ClassVar[dict[str, tuple[int, str]]] = {
        "128": (128000, "标准 128k"),
        "192": (192000, "较高 192k"),
        "320": (320000, "高品质 320k"),
        "flac": (999000, "无损 FLAC"),
    }
    """音质 -> (br 参数, 展示名)。网易云用 br 协商，999000 请求无损。"""

    def _quality_prompt_result(self, title: str, author: Any, song_id: str):
        """返回「等待用户选音质」的结果，由主流程发提示并挂起。"""
        options = [(key, self._QUALITY_BR[key][1]) for key in ("128", "192", "320", "flac")]
        default = (self.mycfg.quality or "320").lower()
        if default not in {key for key, _ in options}:
            default = "320"
        return self.result(
            title=title,
            author=author,
            contents=[],
            url=f"https://music.163.com/#/song?id={song_id}",
            extra={
                "quality_prompt": {
                    "title": title,
                    "options": options,
                    "default": default,
                    # dry_run=False：选完音质必须真正下载，不能再走询问分支
                    "rebuild": lambda q: self._parse_song_by_id(
                        song_id, quality=q, dry_run=False
                    ),
                }
            },
        )

    def _requested_key(self, quality: str | None) -> str:
        """这次「想要的音质」——用户选的那档，或配置里的默认档。"""
        key = (quality or self.mycfg.quality or "320").lower()
        return key if key in self._QUALITY_BR else "320"

    def _quality_chain(self, quality: str | None = None) -> list[str]:
        """按配置生成降级顺序：无损拿不到就退 320，再退 128。"""
        preferred = (quality or self.mycfg.quality or "320").lower()
        return {
            "flac": ["flac", "320", "128"],
            "320": ["320", "128"],
            "192": ["192", "128"],
            "128": ["128"],
        }.get(preferred, ["320", "128"])

    @staticmethod
    def _audio_ext_from_url(url: str) -> str:
        """从播放地址推断音频格式后缀，识别不出时回退 mp3。"""
        path = (url or "").split("?", 1)[0]
        ext = path.rsplit(".", 1)[-1].lower() if "." in path else ""
        return ext if ext in {"mp3", "flac", "m4a", "aac", "ogg", "wav"} else "mp3"

    # 2.5 笔记/动态 —— 从桌面版落地页的 event-data 中提取
    @handle(
        "music.163.com/event",
        r"music\.163\.com/event\?[^\s]*?id=(?P<event_id>\d+)[^\s]*",
    )
    async def _parse_event(self, searched: Match[str]):
        url = f"https://{searched.group(0)}"
        query = parse_qs(urlparse(url).query)
        event_id = query.get("id", [""])[0] or searched.group("event_id")
        uid = query.get("uid", [""])[0]

        # 必须带 uid 访问桌面页，否则服务端不下发 event-data
        target = f"https://music.163.com/event?id={event_id}"
        if uid:
            target += f"&uid={uid}"

        headers = self.headers.copy()
        headers["User-Agent"] = self._DESKTOP_UA
        async with self.session.get(
            target, headers=headers, proxy=self.proxy
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"[NCM] 笔记页面请求失败 HTTP {resp.status}")
            page = await resp.text()

        matched = re.search(
            r'id="event-data"[^>]*>\s*(\{.*?\})\s*</textarea>', page, re.S
        )
        if not matched:
            raise ParseException("无法获取网易云笔记内容（页面结构可能已变更）")

        payload = json.loads(unquote(matched.group(1)))
        inner = payload.get("json")
        if isinstance(inner, str):
            inner = json.loads(inner)
        inner = inner or {}

        msg = (inner.get("msg") or "").strip()
        song = inner.get("song") or {}

        # 作者与时间在 event-data 顶层，不在 info 里
        user = payload.get("user") or {}
        author = self.create_author(
            user.get("nickname") or "",
            user.get("avatarUrl") or "",
        )
        raw_time = payload.get("eventTime") or payload.get("showTime") or 0
        timestamp = (raw_time // 1000) or None

        # 图片在顶层 pics（json 里的 pics 字段通常为 null）
        pics = payload.get("pics") or []
        image_urls = [
            p.get("originUrl") or p.get("rectangleUrl")
            for p in pics
            if isinstance(p, dict)
        ]
        image_urls = [u for u in image_urls if u]
        contents = self.create_image_contents(image_urls) if image_urls else []

        text_parts: list[str] = []
        if msg:
            text_parts.append(msg)
        if song:
            artist = " / ".join(a.get("name", "") for a in (song.get("artists") or []))
            line = f"🎵 {song.get('name', '')}"
            if artist:
                line += f" - {artist}"
            text_parts.append(line)
        text = "\n\n".join(text_parts)

        title = song.get("name") or "网易云笔记"

        # 文案走卡片、图片单独成组（多图自动合并转发）
        card_text = text or (f"分享了 {len(contents)} 张笔记图片" if contents else "网易云笔记")
        send_groups: list[SendGroup] = []
        if card_text:
            send_groups.append(SendGroup(contents=[], render_card=True))
        if contents:
            send_groups.append(SendGroup(contents=list(contents)))

        return self.result(
            title=title,
            text=card_text,
            author=author,
            timestamp=timestamp,
            contents=contents,
            send_groups=send_groups,
            url=f"https://music.163.com/event?id={event_id}",
        )

    # 2.6 MV —— 公开详情接口，直接取最高清晰度
    @handle(
        "music.163.com/mv",
        r"music\.163\.com/mv\?[^\s]*?id=(?P<mv_id>\d+)[^\s]*",
    )
    async def _parse_mv(self, searched: Match[str]):
        return await self._fetch_mv(searched.group("mv_id"))

    # fn 分享页的 MV（与站内 MV 共用同一个详情接口）
    # keyword 必须是 URL 的子串（search_url 会先用它做包含判断）
    @handle(
        "mlog-mobile/landing/mv",
        r"fn\.music\.163\.com/[^\s]*?/mv\?[^\s]*?id=(?P<mv_id>\d+)[^\s]*",
    )
    async def _parse_mv_share(self, searched: Match[str]):
        return await self._fetch_mv(searched.group("mv_id"))

    async def _fetch_mv(self, mv_id: str):
        api = f"https://music.163.com/api/mv/detail/?id={mv_id}&type=mp4"
        async with self.session.get(api, headers=self.headers, proxy=self.proxy) as resp:
            if resp.status >= 400:
                raise ClientError(f"[NCM] MV 详情请求失败 HTTP {resp.status}")
            payload = await resp.json(content_type=None)

        data = payload.get("data") or {}
        if not data:
            raise ParseException("无法获取 MV 信息（可能已下架）")

        brs: dict[str, str] = data.get("brs") or {}
        # 键是清晰度（240/480/720/1080），取最高
        best_url = ""
        if brs:
            try:
                best_url = brs[max(brs, key=lambda k: int(k))]
            except (TypeError, ValueError):
                best_url = next(iter(brs.values()))
        if not best_url:
            raise ParseException("该 MV 暂无可用播放地址")

        cover = data.get("cover") or None
        duration = (data.get("duration") or 0) / 1000

        video = self.create_video_content(best_url, cover, duration=duration)
        artist = data.get("artistName") or ""
        artists = data.get("artists") or []
        artist_avatar = None
        if isinstance(artists, list) and artists:
            first_artist = artists[0] if isinstance(artists[0], dict) else {}
            artist_avatar = (
                first_artist.get("img1v1Url")
                or first_artist.get("picUrl")
                or None
            )
        author = self.create_author(artist or "网易云音乐", artist_avatar)
        desc = (data.get("desc") or "").strip()

        return self.result(
            title=data.get("name") or "网易云 MV",
            text=desc or None,
            author=author,
            contents=[video],
            url=f"https://music.163.com/mv?id={mv_id}",
        )

    # 2.7 Mlog（云村动态）—— 分享页内嵌 __INITIAL_PROPS__.mlogInfo
    @handle(
        "music.163.com/mlog",
        r"music\.163\.com/mlog\?[^\s]*?id=(?P<mlog_id>[A-Za-z0-9]+)[^\s]*",
    )
    @handle(
        "mlog-mobile/landing/mlog",
        r"fn\.music\.163\.com/[^\s]*?/mlog\?[^\s]*?id=(?P<mlog_id>[A-Za-z0-9]+)[^\s]*",
    )
    async def _parse_mlog(self, searched: Match[str]):
        mlog_id = searched.group("mlog_id")
        # 统一走分享页：数据结构完整，且只带 id 即可
        page_url = (
            "https://fn.music.163.com/g/mlog/mlog-mobile/landing/mlog"
            f"?id={mlog_id}"
        )

        headers = self.headers.copy()
        headers["User-Agent"] = (
            "Mozilla/5.0 (iPhone; CPU iPhone OS 16_6 like Mac OS X) "
            "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.6 "
            "Mobile/15E148 Safari/604.1"
        )
        async with self.session.get(
            page_url, headers=headers, proxy=self.proxy
        ) as resp:
            if resp.status >= 400:
                raise ClientError(f"[NCM] Mlog 页面请求失败 HTTP {resp.status}")
            page = await resp.text()

        matched = re.search(
            r"window\.__INITIAL_PROPS__\s*=\s*(\{.*?\})\s*;?\s*</script>",
            page,
            re.S,
        )
        if not matched:
            raise ParseException("无法获取 Mlog 数据（页面结构可能已变更）")

        raw = re.sub(
            r"(?<=[:\[,])\s*undefined\s*(?=[,\]}])", "null", matched.group(1)
        )
        props = json.loads(raw)
        node = props.get("mlogInfo") or {}
        resource = node.get("resource") or {}
        content = resource.get("content") or {}

        # 作者与发布时间在 resource 层
        profile = resource.get("profile") or {}
        author = self.create_author(
            profile.get("nickname") or "",
            profile.get("avatarUrl") or "",
        )
        raw_time = resource.get("pubTime") or 0
        timestamp = (raw_time // 1000) or None

        title = content.get("title") or "网易云 Mlog"
        text = (content.get("text") or "").strip()
        # 标题与正文相同时只保留一份
        if text == title:
            text = ""

        contents = []
        video = content.get("video") or {}
        url_infos = video.get("urlInfos") or []
        if url_infos:
            best = max(
                url_infos,
                key=lambda x: (x.get("width") or 0) * (x.get("height") or 0),
            )
            video_url = best.get("url") or best.get("playUrl") or best.get("src")
            if video_url:
                contents.append(
                    self.create_video_content(
                        video_url,
                        video.get("coverUrl") or video.get("cover"),
                        duration=(video.get("duration") or 0) / 1000,
                    )
                )

        images = content.get("image") or []
        image_urls = [
            i.get("originUrl") or i.get("url")
            for i in images
            if isinstance(i, dict)
        ]
        image_urls = [u for u in image_urls if u]
        if image_urls:
            contents.extend(self.create_image_contents(image_urls))

        if not contents:
            # 纯文字动态：交给上层发文本
            return self.result(
                title=title,
                text=text or title,
                author=author,
                timestamp=timestamp,
                contents=[],
                url=page_url,
            )

        # 文案走卡片（封面取视频封面），视频单独成组发送
        send_groups: list[SendGroup] = []
        if title or text:
            send_groups.append(SendGroup(contents=[], render_card=True))
        send_groups.append(SendGroup(contents=list(contents)))

        return self.result(
            title=title,
            text=text or None,
            author=author,
            timestamp=timestamp,
            contents=contents,
            send_groups=send_groups,
            url=page_url,
        )

    # 3. 直链 mp3 —— 直接下载
    # 主机名必须完整锚定在 music.126.net（允许 p1/p2 这类 CDN 子域），
    # 不能写成 [^/]*music\.126\.net，否则
    # http://127.0.0.1:8080?music.126.net/a.mp3 这种 SSRF 构造也能命中。
    @handle(
        "music.126.net",
        r"https?://(?:[A-Za-z0-9-]+\.)*music\.126\.net/"
        r"[^\s?#]*\.mp3(?:\?[^\s#]*)?(?=\s|$|[\"'\)\]，。！？；：、])",
    )
    async def _parse_direct_mp3(self, searched: Match[str]):
        url = searched.group(0)  # 整条 url
        audio = self.create_audio_content(url, name="网易云音乐.mp3")
        return self.result(
            title="网易云音乐",
            text="直链音频",
            contents=[audio],
            # 同样是「只要音频文件」，不额外补发标题与说明
            send_groups=[
                SendGroup(contents=[audio], render_card=False, send_text=False)
            ],
            url=url,
        )

    @handle(
        "music.163.com/song/media/outer/url",
        r"(https?://music\.163\.com/song/media/outer/url\?[^>\s]+)",
    )
    async def _parse_private_outer(self, searched: Match[str]):
        # 整条原始 URL 就是直链
        private_url = searched.group(0)
        # 外链直链带 id 参数，用它查歌名，避免发送时显示随机文件名
        name = await self._song_name_by_id(private_url) or "网易云音乐.mp3"
        audio = self.create_audio_content(private_url, name=name)
        return self.result(
            title="网易云音乐（私人直链）",
            text="直链音频",
            contents=[audio],
            send_groups=[
                SendGroup(contents=[audio], render_card=False, send_text=False)
            ],
            url=private_url,
        )

    async def _song_name_by_id(self, url: str) -> str | None:
        """从含 id 参数的直链里取歌曲 ID，查详情拿到「歌名（别名）.mp3」"""
        query = parse_qs(urlparse(url).query)
        song_id = (query.get("id") or [""])[0].strip()
        if not song_id.isdigit():
            return None
        detail_url = (
            f"https://music.163.com/api/song/detail/?id={song_id}&ids=[{song_id}]"
        )
        try:
            async with self.session.get(detail_url, headers=self.headers) as resp:
                if resp.status >= 400:
                    return None
                detail = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug(f"[NCM] 直链取歌名失败: {exc}")
            return None
        songs = detail.get("songs") or []
        if not songs:
            return None
        title = (songs[0].get("name") or "").strip()
        if not title:
            return None
        aliases = songs[0].get("alias") or []
        sub_title = aliases[0] if aliases else ""
        display = f"{title}{'（' + sub_title + '）' if sub_title else ''}"
        return f"{display}.mp3"
