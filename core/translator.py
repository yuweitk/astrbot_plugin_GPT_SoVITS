import re

from astrbot.api import logger
from astrbot.core.platform.astr_message_event import AstrMessageEvent

from .config import PluginConfig

# 匹配假名（平假名 + 片假名）
_KANA = re.compile(r"[\u3040-\u309F\u30A0-\u30FF]")
# 匹配中日韩统一表意文字
_CJK = re.compile(r"[\u4E00-\u9FFF]")
# 假名占「假名+汉字」的比例达到该值才判为日语（中文回复里偶尔夹引用的日语
# 短语假名占比很低，不能一看到假名就当整条日语、跳过翻译）
_JA_KANA_RATIO = 0.35
# 拉丁字母：TTS 念英文会带很重的口音，翻译时要求改写成片假名读音
_LATIN = re.compile(r"[A-Za-z]")
# 合成前校验：「算日语」的假名占比下限（比 detect_lang 宽松，只要确实带假名即算）
_JA_MIN_KANA_RATIO = 0.2


_LATIN_LETTER_KANA = {
    "A": "エー", "B": "ビー", "C": "シー", "D": "ディー", "E": "イー",
    "F": "エフ", "G": "ジー", "H": "エイチ", "I": "アイ", "J": "ジェイ",
    "K": "ケー", "L": "エル", "M": "エム", "N": "エヌ", "O": "オー",
    "P": "ピー", "Q": "キュー", "R": "アール", "S": "エス", "T": "ティー",
    "U": "ユー", "V": "ヴイ", "W": "ダブリュー", "X": "エックス", "Y": "ワイ",
    "Z": "ゼット",
}


def letters_to_kana(text: str) -> str:
    """最后兜底：把残留的英文字母按字母逐个读成片假名（AI→エーアイ）。"""
    def repl(m: re.Match) -> str:
        return "".join(_LATIN_LETTER_KANA.get(ch.upper(), ch) for ch in m.group(0))

    return re.sub(r"[A-Za-z]+", repl, text)


def is_japanese(text: str) -> bool:
    """给 TTS 的文本是否算纯日语（这一音色只读日语）。

    条件：
    - 必须含假名（kana），且假名 / (假名+汉字) ≥ 0.2；
    - 不允许残留拉丁字母（英文单词没转成片假名时不放行）。
    中文文本 kana=0 → False。此函数是「绝不让中文/英文进日语 TTS」的最后一道闸。
    """
    if not text or not text.strip():
        return False
    if _LATIN.search(text):
        return False
    kana = len(_KANA.findall(text))
    if kana == 0:
        return False
    han = len(_CJK.findall(text))
    return kana / (kana + han) >= _JA_MIN_KANA_RATIO


# 译文「悬空结尾」：句子没收完就停的常见形态（如「…かどうか。」「…って。」）
_DANGLING_TAIL = re.compile(
    r"(かどうか|かどう|けど|けれども|けれど|のに|ので|し|ば|たら|なら|れば)"
    r"[。！？!?…、,\.\s]*$"
)
# 合法的句末收尾（句末标点或右括号/引号）
_TERMINAL_TAIL = re.compile(r"[。！？!?…」』）)\]】\"”’]$")


def looks_complete_ja(text: str) -> bool:
    """判断日语译文是否「说完了」：以句末标点收尾，且不是悬空词结尾。"""
    t = (text or "").strip()
    if not t:
        return False
    if not _TERMINAL_TAIL.search(t):
        return False
    return not _DANGLING_TAIL.search(t)


def detect_lang(text: str) -> str:
    """粗判文本语言：'ja' / 'zh' / 'other'

    用「假名占比」判日语，而不是「出现任意假名就判日语」：
    中文回复里引用一句日语（如片假名书名/示例）时占比很低，仍按中文处理，
    否则会跳过翻译、把中文原文直接送进日语 TTS。
    """
    if not text or not text.strip():
        return "other"
    kana = len(_KANA.findall(text))
    han = len(_CJK.findall(text))
    if kana == 0:
        return "zh" if han else "other"
    if kana / (kana + han) >= _JA_KANA_RATIO:
        return "ja"
    return "zh" if han else "ja"


class Translator:
    """日中互译，供 TTS 合成与附带文本使用。"""

    SYSTEM_PROMPT = (
        "你是一名专业的日中翻译。请把用户给出的文本翻译成{target}。\n"
        "要求：\n"
        "1. 只输出译文本身，不要输出解释、原文、引号或任何多余内容。\n"
        "2. 保持原意与语气（亲昵、吐槽、生气等情绪要保留）。\n"
        "3. 使用日常口语表达，不要用书面语或敬语堆砌。\n"
        "4. 不要添加原文没有的内容。"
    )

    # 只对「日语译文」追加的 TTS 友好规则：
    # - 中文人名/昵称保留汉字时（雨爲→雨為）日语 TTS 会念成乱码，改片假名音译；
    # - 英文单词保留拉丁字母时日语 TTS 口音很重，改写片假名读音；
    # - 其他语言/符号不确定读法时，一律写成五十音（片假名/平假名）读音。
    JA_TTS_RULES = (
        "\n5. 中文人名、昵称不写汉字，按中文读音用片假名音译"
        "（张伟→ジャン・ウェイ，雨爲→ユーウェイ）。\n"
        "6. 输出中不要出现英文字母：英文单词、品牌、缩写按读音改写成片假名"
        "（Windows 11→ウィンドウズイレブン，Python→パイソン，live→ライブ，"
        "YouTube→ユーチューブ，OK→オーケー）。\n"
        "7. 任何其他语言或符号（韩文、俄文、希腊字母、特殊符号、表情等）如果"
        "不确定在日语里怎么读，就一律按读音改写成五十音（片假名/平假名），"
        "输出里只留日语假名、汉字和标点，不要保留其他文字。\n"
        "8. 每一句都要写完整，句末要有句号/问号等收尾，不要停在"
        "「～かどうか」「～って」「～けど」这类半截上。"
    )

    # 第一遍翻译仍残留英文/其他文字时，补一次专门的改写
    LATIN_FIX_PROMPT = (
        "下面是一句日语。句子里残留了英文字母或其他非日语文字，请只把其中的"
        "英文单词/缩写/其他语言按读音改成日语片假名"
        "（如 API→エーピーアイ、iPhone→アイフォーン、App→アプリ、"
        "JSON→ジェイソン、AI→エーアイ），其余部分原样保留。"
        "只输出改好的整句日语，不要加任何解释。"
    )

    def __init__(self, config: PluginConfig):
        self.cfg = config

    async def _chat(self, event: AstrMessageEvent, system_prompt: str, text: str) -> str | None:
        try:
            provider = self.cfg.get_translate_provider(event.unified_msg_origin)
            resp = await provider.text_chat(
                system_prompt=system_prompt,
                prompt=text,
            )
            result = (resp.completion_text or "").strip()
            result = result.strip("\"“”「」『』' \n\t")
            return result or None
        except Exception as e:
            logger.warning(f"[GSV] 翻译请求失败: {e}")
            return None

    async def _translate(
        self, event: AstrMessageEvent, text: str, target: str, extra_rules: str = ""
    ) -> str | None:
        system_prompt = self.SYSTEM_PROMPT.format(target=target) + extra_rules
        result = await self._chat(event, system_prompt, text)
        if not result:
            logger.warning("[GSV] 翻译结果为空，回退原文")
        return result

    async def _latin_to_kana(self, event: AstrMessageEvent, text: str) -> str:
        """把日语译文里残留的英文改写成片假名（补一次 LLM；再不行按字母逐个读五十音）。"""
        if not _LATIN.search(text):
            return text
        fixed = await self._chat(event, self.LATIN_FIX_PROMPT, text)
        if fixed and not _LATIN.search(fixed):
            return fixed
        cand = fixed or text
        if _LATIN.search(cand):
            cand = letters_to_kana(cand)
            logger.info(f"[GSV] 英文按五十音逐字母兜底改写: {cand[:60]}")
        return cand

    async def to_japanese(self, event: AstrMessageEvent, text: str) -> str | None:
        """翻译成日语；译文不像日语或话说半截会再试一次，但不阻塞（最终仍用最后一次译文）。"""
        last: str | None = None
        for attempt in range(2):
            extra = self.JA_TTS_RULES
            if attempt:
                extra += (
                    "\n再次强调：整句必须用日语输出，中文、英文和其他语言/符号"
                    "不确定读法时都要按五十音（假名/片假名）写出来；"
                    "每一句都要写完整，不要停在「～かどうか」「～って」「～けど」这种半截上。"
                )
            ja = await self._translate(
                event, text, "自然的口语化日语", extra_rules=extra
            )
            if ja:
                last = ja
                if is_japanese(ja) and looks_complete_ja(ja):
                    break
                if not is_japanese(ja):
                    logger.warning(f"[GSV] 日语译文里仍有中文/英文，重新试一次：{ja[:80]}")
                else:
                    logger.warning(f"[GSV] 日语译文结尾像没说完（悬空），重新试一次：{ja[-60:]}")
        if not last:
            return None
        return await self._latin_to_kana(event, last)

    async def to_chinese(self, event: AstrMessageEvent, text: str) -> str | None:
        return await self._translate(event, text, "简体中文")

    async def prepare(
        self, event: AstrMessageEvent, text: str
    ) -> tuple[str, str | None]:
        """返回 (用于合成的文本, 用于附带显示的中文文本)。

        - 中文原文 → 合成用日语，附带中文原文
        - 日语原文 → 合成用日语原文（英文词先转片假名），附带中文译文
        - 其他（纯英文等）→ 也翻成日语再合成，附带原文
        """
        lang = detect_lang(text)

        if lang == "zh":
            ja = await self.to_japanese(event, text)
            return (ja or text, text)

        if lang == "ja":
            zh = await self.to_chinese(event, text)
            ja_tts = await self._latin_to_kana(event, text)
            return (ja_tts, zh)

        ja = await self.to_japanese(event, text)
        return (ja or text, text)
