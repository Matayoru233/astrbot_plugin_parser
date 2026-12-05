"""卡片渲染资源加载测试。

价值：字体/按钮资源缺失时，原来会让插件整体初始化失败（插件直接不工作），
现在应降级为「不渲染卡片」，解析与发送照常。这里把这个降级行为钉住。

在项目根目录运行：
    python -m unittest tests.test_render_resources -v
"""

import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.render import Renderer  # noqa: E402


class TestResourceDegrade(unittest.TestCase):
    def setUp(self):
        self._orig_font = Renderer.DEFAULT_FONT_PATH
        self._orig_button = Renderer.DEFAULT_VIDEO_BUTTON_PATH

    def tearDown(self):
        Renderer.DEFAULT_FONT_PATH = self._orig_font
        Renderer.DEFAULT_VIDEO_BUTTON_PATH = self._orig_button
        Renderer.load_resources()  # 恢复正常状态，避免影响其它测试

    def test_missing_font_does_not_raise(self):
        """字体文件缺失时不应抛异常，只标记为不可用。"""
        Renderer.DEFAULT_FONT_PATH = Path("Z:/no-such-dir/NotoSans-Regular.ttf")
        Renderer.load_resources()
        self.assertFalse(Renderer.resources_ready)

    def test_missing_button_does_not_raise(self):
        """视频按钮缺失时同样只降级，不影响插件启动。"""
        Renderer.DEFAULT_VIDEO_BUTTON_PATH = Path("Z:/no-such-dir/button.png")
        Renderer.load_resources()
        self.assertFalse(Renderer.resources_ready)

    def test_render_card_returns_none_when_not_ready(self):
        """资源未就绪时 render_card 安静返回 None，由发送层走文本兜底。"""
        import asyncio

        Renderer.DEFAULT_FONT_PATH = Path("Z:/no-such-dir/NotoSans-Regular.ttf")
        Renderer.load_resources()

        renderer = Renderer(SimpleNamespace(cache_dir=ROOT / "cache"))
        result = asyncio.run(renderer.render_card(SimpleNamespace()))
        self.assertIsNone(result)

    def test_real_resources_load(self):
        """正常环境下资源应能加载成功，确保上面的降级不是「永远降级」。"""
        Renderer.load_resources()
        self.assertTrue(Renderer.resources_ready)


class TestFallbackFontCandidates(unittest.TestCase):
    def test_has_non_windows_candidates(self):
        """回退字体不能只有 Windows 路径，否则 Docker 部署永远用不上。"""
        # Windows 上 Path("/usr/...") 会渲染成 "\usr\..."，这里统一按 POSIX 形式判断
        paths = [p.as_posix() for p in Renderer.FALLBACK_FONT_PATHS]
        self.assertTrue(paths, "回退字体候选为空")
        self.assertTrue(
            any(p.startswith("/usr/") or p.startswith("/System/") for p in paths),
            f"缺少 Linux/macOS 回退路径: {paths}",
        )


if __name__ == "__main__":
    unittest.main()
