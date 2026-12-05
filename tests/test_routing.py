"""平台链接路由测试。

价值：改正则、加平台时，最容易出的错不是报错，而是某种链接形态悄悄匹配不上——
用户发了链接，插件一声不响，问题很难被发现。这里把各平台的典型链接钉住。

在项目根目录运行：
    python -m unittest tests.test_routing -v
"""

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.exception import ParseException  # noqa: E402
from core.parsers import (  # noqa: E402
    AcfunParser,
    AllcppParser,
    BaseParser,
    BilibiliParser,
    DouyinParser,
    InstagramParser,
    KuaiShouParser,
    NCMParser,
    NGAParser,
    QZoneParser,
    QQMusicParser,
    ShipinhaoParser,
    TikTokParser,
    TwitterParser,
    WeiBoParser,
    XHSParser,
    XiaoheiheParser,
    YouTubeParser,
    ZhihuParser,
)

# (解析器, 链接, 期望命中的关键词)
CASES = [
    (AcfunParser, "https://www.acfun.cn/v/ac1234567", "acfun.cn"),
    (AllcppParser, "https://icp.red/abc123", "icp.red"),
    (BilibiliParser, "https://www.bilibili.com/video/BV1xx411c7mD", "/BV"),
    (BilibiliParser, "https://b23.tv/GVmF2V3", "b23.tv"),
    (BilibiliParser,
     "https://mall.bilibili.com/neul-next/detailuniversal/detail.html?itemsId=1",
     "mall.bilibili.com"),
    (DouyinParser, "https://v.douyin.com/iAbCdEf/", "v.douyin"),
    (InstagramParser, "https://www.instagram.com/p/Cabc123/", "instagram.com"),
    (KuaiShouParser, "https://v.kuaishou.com/abc123", "v.kuaishou"),
    (NCMParser, "https://music.163.com/#/song?id=123456", "music.163.com"),
    (NCMParser, "https://music.163.com/song?id=445450088&uct2=abc", "music.163.com"),
    (NCMParser, "https://music.163.com/m/song?id=2677927305", "music.163.com"),
    (NCMParser, "https://y.music.163.com/m/song?id=123456&userid=1",
     "y.music.163.com"),
    (NCMParser, "https://music.163.com/mv?id=987", "music.163.com/mv"),
    (NCMParser, "https://music.163.com/mlog?id=1a2b3c", "music.163.com/mlog"),
    (NCMParser, "https://163cn.tv/abc123", "163cn.tv"),
    (NGAParser, "https://ngabbs.com/read.php?tid=123456", "ngabbs.com"),
    (QZoneParser, "https://h5.qzone.qq.com/ugc/share/?sid=abc&subtype=3",
     "h5.qzone.qq.com/ugc/share"),
    (ShipinhaoParser, "https://weixin.qq.com/sph/abc123", "weixin.qq.com/sph"),
    (TikTokParser, "https://www.tiktok.com/@user/video/123456", "tiktok.com"),
    (TwitterParser, "https://x.com/user/status/123456", "x.com"),
    (TwitterParser, "https://twitter.com/user/status/123456", "twitter.com"),
    (WeiBoParser, "https://weibo.com/123456/AbCdEf", "weibo.com"),
    (XHSParser,
     "https://www.xiaohongshu.com/explore/68e8e3fa00000000030342ec?xsec_token=ABC",
     "xiaohongshu.com"),
    (XHSParser,
     "https://www.xiaohongshu.com/user/profile/69c4b6c80000000033027409?xhsshare=QQ",
     "xiaohongshu.com/user/profile"),
    (XiaoheiheParser, "https://xiaoheihe.cn/app/bbs/link/abc123",
     "xiaoheihe.cn/app/bbs/link"),
    (QQMusicParser, "https://c6.y.qq.com/base/fcgi-bin/u?__=hnYC1or9qntC",
     "c6.y.qq.com"),
    (QQMusicParser,
     "http://c6.y.qq.com/rsc/fcgi-bin/fcg_pyq_play.fcg?songid=&songmid=001UNXC33a99QQ&songtype=1",
     "c6.y.qq.com/rsc"),
    (QQMusicParser,
     "https://i2.y.qq.com/n3/other/pages/playsong/index.html?platform=11&songmid=004DEfKg0ATnBG",
     "i2.y.qq.com"),
    (QQMusicParser,
     "https://i2.y.qq.com/n3/other/pages/details/mv.html?platform=11&vid=000Sbp5h42cCXT",
     "i2.y.qq.com"),
    (QQMusicParser, "https://y.qq.com/n/ryqq/songDetail/004DEfKg0ATnBG",
     "y.qq.com/n/ryqq"),
    (QQMusicParser, "https://y.qq.com/n/ryqq_v2/mv/000Sbp5h42cCXT",
     "y.qq.com/n/ryqq"),
    (QQMusicParser,
     "https://i.y.qq.com/v8/playsong.html?songmid=004DEfKg0ATnBG",
     "i.y.qq.com"),
    (QQMusicParser,
     "https://i.y.qq.com/v8/playsong.html?songid=740258344#webchat_redirect",
     "i.y.qq.com"),
    (QQMusicParser,
     "https://i.y.qq.com/v8/playsong.html?ADTAG=erweimashare&channelId=10036163&songid=740258344&songtype=0",
     "i.y.qq.com"),
    (YouTubeParser, "https://youtu.be/dQw4w9WgXcQ", "youtu"),
    (ZhihuParser, "https://zhuanlan.zhihu.com/p/123456", "zhuanlan.zhihu.com/p/"),
]


class TestPlatformRouting(unittest.TestCase):
    def test_typical_urls(self):
        for cls, url, expected in CASES:
            with self.subTest(platform=cls.platform.name, url=url):
                keyword, matched = cls.search_url(url)
                self.assertEqual(keyword, expected)
                self.assertIsNotNone(matched)

    def test_unrelated_url_rejected(self):
        """无关链接不应被任何平台认领。"""
        for cls in BaseParser.get_all_subclass():
            with self.subTest(platform=cls.platform.name):
                with self.assertRaises(ParseException):
                    cls.search_url("https://example.com/whatever")

    def test_specific_keyword_wins(self):
        """同一域名下有更具体的关键词时，应优先命中具体的那个。"""
        keyword, _ = NCMParser.search_url("https://music.163.com/mlog?id=abc")
        self.assertEqual(keyword, "music.163.com/mlog")

        keyword, _ = NCMParser.search_url("https://music.163.com/#/song?id=1")
        self.assertEqual(keyword, "music.163.com")

    def test_every_parser_has_patterns(self):
        """每个注册的解析器都必须至少有一条匹配规则，否则永远不会被调用。"""
        for cls in BaseParser.get_all_subclass():
            with self.subTest(platform=cls.platform.name):
                self.assertTrue(cls._key_patterns, f"{cls.__name__} 没有任何匹配规则")


if __name__ == "__main__":
    unittest.main()
