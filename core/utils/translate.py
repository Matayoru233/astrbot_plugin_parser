"""含外文内容的中文翻译，供 X 与 Pixiv 等解析器共用。

判定策略（2026-12-05 定稿）：纯中文不翻译；只要夹了外文（哪怕夹在汉字里）
就翻译，并让大模型说明外文词的含义（如「Cursor（AI 编辑器）」）。
"""

from __future__ import annotations

import re
from asyncio import timeout
from typing import ClassVar

from aiohttp import ClientTimeout
from astrbot.api import logger

_TRANSLATE_TIMEOUT = 30.0
"""整次翻译（大模型 + 回退）的最长等待秒数；超时直接用原文，避免拖慢解析。

思考型模型翻译一段推文实测约 14 秒（思考 token 占大头），留到 30 秒再放弃；
原来的 12 秒会把正常的思考响应全判成超时，推文因此完全没有译文。
"""


class TranslateMixin:
    """给解析器提供「含外文就翻译」的能力。

    宿主类需要提供：
    - ``self.mycfg.enable_translate``：显式设为 False 时跳过翻译
    - ``self.context``：AstrBot 上下文，用于获取用户配置的大模型
    - ``self.session`` / ``self.proxy``：Google 翻译回退使用
    """

    @staticmethod
    def _has_translatable_content(text: str) -> bool:
        """剥离链接、#标签、@提及与 emoji 后，是否仍存在可翻译的正文"""
        stripped = re.sub(r"https?://\S+|#\S+|@\w+", " ", text)
        return any(ch.isalpha() for ch in stripped)

    @staticmethod
    def _has_foreign_content(text: str) -> bool:
        """是否需要翻译：剔除链接、标签、提及、数字后仍有外文字符。

        纯中文推文不翻译；只要夹了外文（拉丁字母/假名/谚文/西里尔等）就翻译，
        让不懂该外文的读者也能看懂。直接检测字符比用汉字占比猜更准。
        """
        cleaned = re.sub(
            r"https?://\S+"
            r"|www\.\S+"
            r"|\b[\w-]+\.(?:com|cn|net|org|io|me|jp|co|tv|app)\b\S*"
            r"|#\S+"
            r"|@\w+"
            r"|\d+",
            " ",
            text,
        )
        return any(
            ch.isalpha() and not ("\u4e00" <= ch <= "\u9fff") for ch in cleaned
        )

    @staticmethod
    def _detect_language(text: str) -> str:
        """粗判推文原文语言，用于「翻译自xx」标题。

        仅作为兜底：大模型未按格式返回语言、或译文来自 Google 翻译却缺
        语言代码时使用。不引入语言识别库，按 Unicode 字符区判断。
        顺序很关键——日文里大量使用汉字，必须先判假名再判汉字，
        否则日文会被误认成中文。
        """
        if any("\u3040" <= ch <= "\u30ff" for ch in text):
            return "日文"
        if any("\uac00" <= ch <= "\ud7af" for ch in text):
            return "韩文"
        if any("\u0600" <= ch <= "\u06ff" for ch in text):
            return "阿拉伯文"
        if any("\u0400" <= ch <= "\u04ff" for ch in text):
            return "俄文"
        if any("\u0e00" <= ch <= "\u0e7f" for ch in text):
            return "泰文"
        if any("\u4e00" <= ch <= "\u9fff" for ch in text):
            return "中文"
        if any("a" <= ch.lower() <= "z" for ch in text):
            return "英文"
        return "外文"

    # Google 翻译返回的 ISO 639-1 代码 → 中文名
    _LANG_NAMES: ClassVar[dict[str, str]] = {
        "ja": "日文",
        "en": "英文",
        "ko": "韩文",
        "zh": "中文",
        "ru": "俄文",
        "th": "泰文",
        "ar": "阿拉伯文",
        "fr": "法文",
        "de": "德文",
        "es": "西班牙文",
        "pt": "葡萄牙文",
        "it": "意大利文",
        "nl": "荷兰文",
        "vi": "越南文",
        "id": "印尼文",
        "ms": "马来文",
        "tl": "菲律宾文",
        "fil": "菲律宾文",
        "hi": "印地文",
        "bn": "孟加拉文",
        "tr": "土耳其文",
        "pl": "波兰文",
        "uk": "乌克兰文",
        "fa": "波斯文",
        "he": "希伯来文",
        "el": "希腊文",
        "sv": "瑞典文",
        "no": "挪威文",
        "da": "丹麦文",
        "fi": "芬兰文",
        "cs": "捷克文",
        "ro": "罗马尼亚文",
        "hu": "匈牙利文",
        "bg": "保加利亚文",
        "my": "缅甸文",
        "km": "高棉文",
        "lo": "老挝文",
        "ta": "泰米尔文",
        "ur": "乌尔都文",
        "sr": "塞尔维亚文",
        "hr": "克罗地亚文",
        "sk": "斯洛伐克文",
        "sl": "斯洛文尼亚文",
        "lt": "立陶宛文",
        "lv": "拉脱维亚文",
        "et": "爱沙尼亚文",
        "ka": "格鲁吉亚文",
        "hy": "亚美尼亚文",
        "az": "阿塞拜疆文",
        "kk": "哈萨克文",
        "uz": "乌兹别克文",
        "mn": "蒙古文",
        "ne": "尼泊尔文",
        "si": "僧伽罗文",
    }

    # 大模型可能用英文名描述语言，做一层归一
    _LANG_EN_ALIAS: ClassVar[dict[str, str]] = {
        "japanese": "日文",
        "english": "英文",
        "korean": "韩文",
        "chinese": "中文",
        "russian": "俄文",
        "thai": "泰文",
        "arabic": "阿拉伯文",
        "french": "法文",
        "german": "德文",
        "spanish": "西班牙文",
        "portuguese": "葡萄牙文",
        "italian": "意大利文",
        "vietnamese": "越南文",
        "indonesian": "印尼文",
        "malay": "马来文",
        "filipino": "菲律宾文",
        "hindi": "印地文",
        "turkish": "土耳其文",
        "polish": "波兰文",
        "ukrainian": "乌克兰文",
        "dutch": "荷兰文",
        "greek": "希腊文",
        "hebrew": "希伯来文",
        "persian": "波斯文",
    }

    @classmethod
    def _normalize_lang(cls, raw: str) -> str | None:
        """把语言代码（ja / ja-JP）或各种写法（日语 / Japanese）统一成「xx文」。"""
        s = (raw or "").strip()
        if not s:
            return None
        # ISO 代码，可能带地区后缀：zh-CN、pt-BR
        base = s.lower().replace("_", "-").split("-")[0]
        if base in cls._LANG_NAMES:
            return cls._LANG_NAMES[base]
        # 英文写法
        if s.lower() in cls._LANG_EN_ALIAS:
            return cls._LANG_EN_ALIAS[s.lower()]
        # 中文写法：日语 → 日文，英文 → 英文
        if s.endswith("语"):
            return s[:-1] + "文"
        if s.endswith("文"):
            return s
        # 纯 ASCII 却两个表都没命中（如 unknown-xx）→ 视为无法识别，
        # 交由调用方回退到字符启发式；非 ASCII 的自由写法（如「吉尔吉斯文」）原样保留
        if base.isascii():
            return None
        return s

    async def _translate_by_llm(self, text: str) -> tuple[str, str | None] | None:
        """用用户已配置的大模型翻译，同时让模型标注原文语言。

        Returns:
            (译文, 语言名)；语言名可能为 None（模型未按格式标注）。
        """
        context = getattr(self, "context", None) or getattr(
            getattr(self, "cfg", None), "context", None
        )
        if context is None:
            return None
        try:
            provider = context.get_using_provider()
        except Exception as exc:
            logger.debug(f"获取模型失败: {exc}")
            return None
        if provider is None:
            return None

        try:
            resp = await provider.text_chat(
                prompt=text,
                system_prompt=(
                    "你是一名翻译。把用户给出的内容完整翻译成自然、通顺的简体中文，"
                    "保留原文语气和口语感。人名、昵称、组合名也要翻译成中文："
                    "汉字姓名写成中文写法（如「前島ちゃん」→「前岛酱」），"
                    "假名写的姓名、昵称按中文音译（如「あいちゃん」→「爱酱」），"
                    "已有通用中文译名的用通用译名。\n"
                    "#话题标签保留 # 号，标签里的外文同样翻成中文。\n"
                    "原文中若夹杂外文单词或短语（如产品名、技术术语），"
                    "请在中文译文中一并说明其含义，例如「Cursor（AI 编辑器）」；"
                    "通用的外文缩写（如 AI、GPU）可保留原样。\n"
                    "第一行只输出原文语言的中文名称，格式严格为【语言：xxx】，"
                    "例如【语言：中文】或【语言：日文】，不要写其它内容；"
                    "从第二行开始输出译文本身，不要解释、不要加引号或前缀。"
                    "如果原文已经是纯中文且没有外文词，译文部分原样返回。"
                ),
            )
        except Exception as exc:
            logger.debug(f"大模型翻译失败: {exc}")
            return None

        result = (getattr(resp, "completion_text", "") or "").strip()
        if not result:
            return None

        # 解析首行的语言标注并剥离，剥离失败则整段当译文（语言回退启发式判断）
        # 注意用贪婪匹配：非贪婪会在遇到「】」前就停下，把「日文」啃成「日」
        lang: str | None = None
        matched = re.match(
            r"^\s*[【\[]?\s*语言\s*[:：]\s*([^】\]\n]{1,20})\s*[】\]]?\s*\n?\s*",
            result,
        )
        if matched:
            candidate = self._normalize_lang(matched.group(1))
            stripped = result[matched.end() :].strip()
            # 只有译文非空才采纳这次剥离，避免把整段吃掉
            if candidate and stripped:
                lang = candidate
                result = stripped

        return (result, lang)

    async def _translate(self, text: str) -> tuple[str, str, str] | None:
        """把含外文的推文翻译成中文；纯中文或翻译失败时返回 None。

        优先使用大模型（质量更好，并让它标注原文语言），
        不可用时回退到 Google 翻译接口（用其返回的检测语言代码）。

        Returns:
            (译文, 原文语言名, 标题文案)。中英混杂的标题用「含外文 · 已译」，
            其余用「翻译自{语言}」。
        """
        if not text.strip():
            return None
        # 只有用户明确关闭时才跳过翻译；旧配置缺该字段时返回 None，仍按默认开启
        if getattr(getattr(self, "mycfg", None), "enable_translate", None) is False:
            return None
        # 没有 AstrBot 上下文（单测、无宿主）时直接跳过：回退的 Google 翻译要走网络
        if getattr(getattr(self, "cfg", None), "context", None) is None:
            return None
        # 只有标签/提及/链接/emoji 时翻译没有意义（如「#バンドリ 🐹💙」）
        if not self._has_translatable_content(text):
            return None
        # 纯中文推文不翻译；只要夹了外文就翻译，让不懂的人也能看懂
        if not self._has_foreign_content(text):
            return None

        try:
            async with timeout(_TRANSLATE_TIMEOUT):
                if translated := await self._translate_by_llm(text):
                    body, lang = translated
                    # 模型没按格式标注语言时，回退按字符区判断
                    lang = lang or self._detect_language(text)
                else:
                    translated = await self._translate_by_google(text)
                    if not translated:
                        return None
                    body, lang = translated
        except TimeoutError:
            logger.debug("翻译超时（%.0fs），直接使用原文", _TRANSLATE_TIMEOUT)
            return None

        # 译文与原文一致说明没有可译内容，不附译文（防重复显示）
        if body.strip() == text.strip():
            return None

        title = "含外文 · 已译" if lang in ("中文", "汉文") else f"翻译自{lang}"
        return (body, lang, title)

    async def _translate_by_google(self, text: str) -> tuple[str, str] | None:
        """回退方案：Google 翻译公开端点。"""
        params = {
            "client": "gtx",
            "sl": "auto",
            "tl": "zh-CN",
            "dt": "t",
            "q": text[:4800],
        }
        try:
            async with self.session.get(
                "https://translate.googleapis.com/translate_a/single",
                params=params,
                proxy=self.proxy,
                timeout=ClientTimeout(total=12),
            ) as resp:
                if resp.status >= 400:
                    return None
                data = await resp.json(content_type=None)
        except Exception as exc:
            logger.debug(f"翻译失败: {exc}")
            return None

        if not isinstance(data, list) or len(data) < 3:
            return None
        lang_code = data[2] if isinstance(data[2], str) else ""
        if lang_code.startswith("zh"):
            return None

        segments = data[0] if isinstance(data[0], list) else []
        translated = "".join(
            seg[0] for seg in segments if isinstance(seg, list) and seg and seg[0]
        ).strip()
        if not translated:
            return None

        # Google 响应里带有检测到的源语言代码，优先采用；缺失时按字符启发式
        lang = self._normalize_lang(lang_code) or self._detect_language(text)
        return (translated, lang)

