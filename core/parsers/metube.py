"""Parse YouTube videos for download through MeTube."""

import re
from typing import ClassVar
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from astrbot.api import logger

from ..config import PluginConfig
from ..constants import COMMON_HEADER
from ..downloaders import AiohttpDownloader, MetubeDownloader, YtDlpDownloader
from ..models import Author, MediaSource, VideoContent
from .base import BaseParser, Platform, handle


class MetubeParser(BaseParser):
    """通过 Metube 服务下载 YouTube 视频的解析器

    流程：提交链接给 Metube -> 轮询任务状态 -> 从 Metube 取回视频文件。
    链接匹配与油管解析器相同，本解析器注册顺序在其之后，
    启用后会在 parser_map 中覆盖油管解析器，接管视频链接的解析。
    """

    # 清晰度回退梯度（与 Metube quality 枚举一致，由高到低）
    QUALITY_LADDER: ClassVar[tuple[str, ...]] = (
        "2160",
        "1440",
        "1080",
        "720",
        "480",
        "360",
        "240",
    )

    # 从 YouTube 链接中提取视频 ID（Metube 的任务 ID 即视频 ID）
    VIDEO_ID_RE: ClassVar[re.Pattern[str]] = re.compile(
        r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z\d_-]{11})"
    )

    # 平台信息
    platform: ClassVar[Platform] = Platform(name="metube", display_name="油管(Metube)")
    YOUTUBE_BASE_URL: ClassVar[str] = "https://www.youtube.com"

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.headers = COMMON_HEADER.copy()
        self.mycfg = config.parser.metube
        self.headers.update({"Referer": f"{self.YOUTUBE_BASE_URL}/"})
        self.metube = MetubeDownloader(
            config,
            base_url=self.mycfg.metube_url or "http://127.0.0.1:8081",
            wait_timeout=self.mycfg.wait_timeout or 600,
            delete_after_fetch=bool(self.mycfg.delete_after_fetch),
        )
        self._resources.push_async_callback(self.metube.close)
        self.downloader = AiohttpDownloader(
            config, headers=self.headers, proxy=self.proxy
        )
        self._resources.push_async_callback(self.downloader.close)
        self.ytdlp = YtDlpDownloader(
            config, headers=self.headers, proxy=self.proxy or None
        )

    @staticmethod
    def _strip_timestamp_param(url: str) -> str:
        """去掉 t= 时间戳参数，避免 Metube 将其解析为裁剪起点"""
        try:
            parts = urlsplit(url)
            pairs = parse_qsl(parts.query, keep_blank_values=True)
            if not any(k == "t" for k, _ in pairs):
                return url
            query = urlencode([(k, v) for k, v in pairs if k != "t"])
            return urlunsplit(parts._replace(query=query))
        except ValueError:
            return url

    # ---------------- 解析 ----------------

    @handle("youtu", r"youtu\.be/[A-Za-z\d\._\?%&\+\-=/#]+")
    @handle(
        "youtube",
        r"youtube\.com/(?:watch|shorts)(?:/[A-Za-z\d_\-]+|\?v=[A-Za-z\d_\-]+)",
    )
    async def _parse_video(self, searched: re.Match[str]):
        return await self.parse_video(searched)

    async def parse_video(self, searched: re.Match[str]):
        # 从匹配对象中获取原始URL；两个匹配模式均从域名开始，需补全协议
        url = searched.group(0)
        if not url.startswith(("http://", "https://")):
            url = f"https://{url}"
        video_id = match.group(1) if (match := self.VIDEO_ID_RE.search(url)) else None
        cache_name = f"{video_id}.mp4" if video_id else None

        # 缓存判断：仅比对视频 ID，命中即直接发送本地缓存
        # （不提取元数据、不提交 Metube）
        if cache_name:
            cache_path = self.cfg.temp_dir / cache_name
            try:
                size = cache_path.stat().st_size
            except FileNotFoundError:
                pass
            else:
                logger.info(f"[metube] 命中缓存: {cache_name}")
                return self.result(
                    contents=[
                        VideoContent(
                            MediaSource.from_path(cache_path),
                            size=size,
                        )
                    ],
                    url=url,
                )

        # 第一层限制：本地提取元数据，时长超限直接拒绝；
        # 体积按清晰度上限逐级回退，选出不撞墙的最高档
        quality: str | None = None
        duration = 0.0
        raw = await self._extract_video_meta(url)
        if raw is not None:
            duration = float(raw.get("duration") or 0)
            if duration > self.cfg.max_duration:
                reason = f"时长 {duration / 60:.1f} 分钟超限"
                logger.info(f"[metube] 视频超限, 跳过 Metube 下载 | {reason} | {url}")
                return self._reject_result(raw, reason)

            ladder = self._quality_ladder()
            chosen = None
            chosen_est = None
            for rung in ladder:
                est = self._estimate_size(raw, duration, rung)
                # 无法估算的档位按可选处理，由第二层实际大小兜底
                if est is None or est <= self.cfg.max_size:
                    chosen, chosen_est = rung, est
                    break
            if chosen is None:
                floor_est = self._estimate_size(raw, duration, ladder[-1])
                reason = (
                    f"预估体积 {floor_est / 1048576:.1f}MB 超限"
                    if floor_est
                    else "预估体积超限"
                )
                logger.info(f"[metube] 视频超限, 跳过 Metube 下载 | {reason} | {url}")
                return self._reject_result(raw, reason)
            est_mb = (
                f"{chosen_est / 1048576:.1f}MB" if chosen_est is not None else "未知"
            )
            logger.info(f"[metube] 清晰度选择: {chosen} (预估 {est_mb}) | {url}")
            quality = chosen

        source = self.metube.download(
            self._strip_timestamp_param(url),
            video_id=video_id,
            canonical_url=f"{self.YOUTUBE_BASE_URL}/watch?v={video_id}"
            if video_id
            else None,
            file_name=cache_name,
            quality=quality or self.mycfg.video_quality or "720",
            codec=self.mycfg.video_codec or "h264",
            format=self.mycfg.video_format or "mp4",
        )
        title = (raw.get("title") or "") if raw else ""
        thumbnail = raw.get("thumbnail") if raw else None
        return self.result(
            title=title,
            author=Author(raw["channel"]) if raw and raw.get("channel") else None,
            contents=[
                VideoContent(
                    source,
                    cover=self.downloader.download(thumbnail, default_suffix=".jpg")
                    if isinstance(thumbnail, str)
                    and thumbnail.startswith(("http://", "https://"))
                    else None,
                    duration=duration,
                    title=title,
                )
            ],
            timestamp=raw.get("timestamp") if raw else None,
            url=url,
        )

    def _reject_result(self, raw: dict, reason: str):
        """超限视频返回纯文本说明，不提交 Metube"""
        return self.result(
            title=raw.get("title") or "",
            author=Author(raw["channel"]) if raw.get("channel") else None,
            text=f"视频{reason}, 已跳过下载",
        )

    async def _extract_video_meta(self, url: str) -> dict | None:
        """Extract local video metadata with yt-dlp's Node.js runtime enabled.

        Args:
            url: Video URL to inspect.

        Returns:
            Video metadata, or None if extraction fails and Metube should handle it.
        """
        try:
            return await self.ytdlp.extract_raw(url, node=True, no_warnings=True)
        except Exception as e:
            logger.warning(f"[metube] 本地提取视频信息失败, 将由 Metube 全权处理: {e}")
            return None

    def _quality_ladder(self) -> list[str]:
        """从配置的清晰度上限向下构造回退梯度"""
        top = str(self.mycfg.video_quality or "720")
        if top == "worst":
            # worst 语义为最低画质：直接取 Metube 最低枚举档，不再向上回退
            # （Metube 自身对 worst 不加分辨率限制，等价于 best，需单独处理）
            return ["240"]
        if top == "best":
            # best 不加分辨率限制，先试不限档再逐级降
            return ["best", *self.QUALITY_LADDER]
        cap = int(top)
        return [q for q in self.QUALITY_LADDER if int(q) <= cap]

    def _estimate_size(
        self, raw: dict, duration: float, quality: str | None = None
    ) -> int | None:
        """按 Metube 选择器口径估算指定清晰度下的体积（字节），无法估算返回 None

        Metube 视频选择器: bestvideo[height<=Q]{codec}{ext}+bestaudio{ext}/best{ext}
        体积来源优先级: filesize > filesize_approx > tbr*时长
        """
        quality = quality or str(self.mycfg.video_quality or "720")
        cap = int(quality) if quality.isdigit() else None
        want_mp4 = str(self.mycfg.video_format or "mp4") == "mp4"
        codec_re = {
            "h264": r"^(h264|avc)",
            "h265": r"^(h265|hevc)",
            "av1": r"^av0?1",
            "vp9": r"^vp0?9",
        }.get(str(self.mycfg.video_codec or "h264"))

        def size_of(fmt: dict) -> int | None:
            for key in ("filesize", "filesize_approx"):
                size = fmt.get(key)
                if isinstance(size, (int, float)) and size > 0:
                    return int(size)
            tbr = fmt.get("tbr")
            if isinstance(tbr, (int, float)) and tbr > 0 and duration > 0:
                return int(tbr * 1000 / 8 * duration)
            return None

        def height_ok(fmt: dict) -> bool:
            height = fmt.get("height")
            return cap is None or (isinstance(height, (int, float)) and height <= cap)

        video_cands: list[tuple[int, bool]] = []  # (体积, 是否符合编码偏好)
        audios: list[int] = []
        progressive: list[int] = []
        for fmt in raw.get("formats") or []:
            if not isinstance(fmt, dict):
                continue
            vcodec, acodec = fmt.get("vcodec"), fmt.get("acodec")
            is_video, is_audio = (
                vcodec not in (None, "none"),
                acodec not in (None, "none"),
            )
            # [height<=Q] 仅约束含视频流的格式；bestaudio 无分辨率过滤
            if is_video and not height_ok(fmt):
                continue
            size = size_of(fmt)
            if size is None:
                continue
            if is_video and is_audio:
                # 渐进式格式（选择器最后的 best 兜底分支）
                if not want_mp4 or fmt.get("ext") == "mp4":
                    progressive.append(size)
            elif is_video:
                if not want_mp4 or fmt.get("ext") == "mp4":
                    video_cands.append(
                        (
                            size,
                            bool(codec_re and re.search(codec_re, str(vcodec))),
                        )
                    )
            elif is_audio:
                if not want_mp4 or fmt.get("ext") == "m4a":
                    audios.append(size)

        if video_cands:
            # 优先符合编码偏好的流，无匹配时 Metube 会回退到不限编码的分支
            prefer = [s for s, ok in video_cands if ok]
            best_video = max(prefer) if prefer else max(s for s, _ in video_cands)
            # 音频体积未知时仅按视频流估算（偏小，由第二层实际大小兜底）
            return best_video + (max(audios) if audios else 0)
        return max(progressive) if progressive else None
