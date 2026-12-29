"""LLM 情绪标记：让主 LLM 在回复开头写 [EMO:情绪名]，插件解析后剥离并用于选情绪条目。

参考 astrbot_plugin_tts_emotion_router 的 marker 机制（取其精华）：
- 提示词注入由 on_llm_request 完成，不额外调 LLM 判断情绪；
- 解析后把标记从消息里删掉，用户看不到；
- 标记值直接使用本插件「情绪条目」的 name（温柔/开心/生气 …），而不是另一套写死的英文情绪表。

去其糟粕：
- 不做 18 分类英文情绪 / keyword 映射表那一大套，只认插件里已配置的条目名；
- 不做 session 级 pending 状态，单次回复内闭环。
"""

from __future__ import annotations

import re

from astrbot.api import logger

from .config import PluginConfig


class EmotionMarker:
    def __init__(self, config: PluginConfig):
        self.cfg = config.emotion_marker
        self.tag = (str(self.cfg.tag or "EMO").strip() or "EMO")

    @property
    def enabled(self) -> bool:
        return bool(self.cfg.enabled)

    def build_instruction(self, names: list[str]) -> str:
        """给主 LLM 的系统提示词：让它输出情绪标记。names 为情绪条目名。"""
        hint = (self.cfg.prompt_hint or "").strip()
        if hint:
            return hint
        labels = "、".join(names)
        return (
            f"【语音情绪标记】请在每次回复的最开头只输出一个情绪标记，格式严格为："
            f"[{self.tag}:情绪名]，其中情绪名只能从以下列表中选择：{labels}。"
            "没有合适的选择时可省略该标记。该标记仅供系统解析情绪，不会显示给用户；"
            "输出标记后立刻继续正常作答，不要解释或复述该标记。"
        )

    def parse(self, text: str) -> tuple[str, str | None]:
        """从文本中提取并删除情绪标记，返回 (清理后的文本, 情绪名或 None)。"""
        if not text:
            return text, None
        if not self.enabled:
            return text, None
        label = None
        # 支持 [EMO:开心] / [EMO：开心] / 【EMO:开心】 / （EMO:开心）
        pat = re.compile(
            rf"[\[\(【（]\s*{re.escape(self.tag)}\s*[:：\-]?\s*([^\[\]\(\)【】（）\s]+?)\s*[\]\)】）]",
            re.IGNORECASE,
        )
        for m in pat.finditer(text):
            if label is None:
                label = m.group(1).strip()
        cleaned = pat.sub("", text)
        cleaned = cleaned.lstrip("\ufeff \t\r\n")
        if cleaned != text:
            cleaned = cleaned.lstrip()
        return cleaned, label
