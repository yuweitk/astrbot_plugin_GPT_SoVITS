# config.py
from __future__ import annotations

from typing import Any

import yaml

from astrbot.api import logger

from .config import ConfigNode, PluginConfig


class EmotionEntry(ConfigNode):
    name: str
    keywords: list[str]
    ref_audio_path: str
    prompt_text: str
    prompt_lang: str
    speed_factor: float
    fragment_interval: float
    voice: str | None

    def __init__(self, data: dict[str, Any]):
        super().__init__(data)
        self.ref_audio_path = PluginConfig.normalize_path(self.ref_audio_path)

    @property
    def speed_multiplier(self) -> float:
        """情绪语速系数 —— 相对「全局基准语速」的倍率。

        规则（参考 emotion_router 的 speed_map 分层思路）：
        - 全局基准语速只由 `default_params.speed_factor`（gsv）/
          `siliconflow.speed`（硅基流动）这一个旋钮控制；
        - 情绪条目里的 speed_factor 是**相对系数**：1.0 = 不调整，
          <1.0 更慢，>1.0 更快；
        - 最终语速 = 全局基准语速 × 本系数（在 service 层计算并做范围钳制）；
        - 缺省 / 0 / 非法值按 1.0 处理（即跟随全局语速，不做情绪偏移）。
        """
        try:
            value = float(self.speed_factor)
        except (TypeError, ValueError):
            return 1.0
        if value <= 0:
            return 1.0
        return value

    def to_params(self) -> dict[str, Any]:
        return {
            "ref_audio_path": self.ref_audio_path,
            "prompt_text": self.prompt_text,
            "prompt_lang": self.prompt_lang,
            # 注意：这里是「情绪语速系数」，不是最终语速；
            # 最终语速由 service 层 = 全局基准语速 × 系数 得到。
            "speed_factor": self.speed_multiplier,
            "fragment_interval": self.fragment_interval,
        }

    def to_sf_params(self, default_voice: str = "") -> dict[str, Any]:
        """硅基流动 TTS 的参数：音色 / 语速系数。

        注：CosyVoice2 的「语气指令」（<|endofprompt|> 前缀）在日语文本上
        会复读/生成 24s 长音频（实测中/日指令都一样），已整体移除。
        """
        voice = (self.voice or "").strip() or default_voice
        return {
            "voice": voice,
            "speed_factor": self.speed_multiplier,
        }


class EntryManager:
    def __init__(self, config: PluginConfig):
        self.cfg = config
        self.entries: list[EmotionEntry] = [
            EmotionEntry(item) for item in self.cfg.entry_storage
        ]
        self.load_builtin_entry()
        logger.debug(f"已注册情绪：{self.get_names()}")

    def load_builtin_entry(self) -> None:
        if self.entries:
            return
        file = self.cfg.builtin_entry_file
        try:
            with file.open("r", encoding="utf-8") as f:
                data: list[dict[str, Any]] = yaml.safe_load(f) or []
                self.add_entry(data)
        except Exception as e:
            logger.error(e)

    def add_entry(self, data: list[dict[str, Any]], key="name") -> None:
        existed = {e.name for e in self.entries}
        new_items: list[dict[str, Any]] = []

        for item in data:
            if key not in item or item[key] in existed:
                continue
            self.cfg.entry_storage.append(item)
            new_items.append(item)
            self.entries.append(EmotionEntry(item))

        if new_items:
            self.cfg.save_config()
            logger.info(f"已加载提示词：{[item[key] for item in new_items]}")

    def get_names(self) -> list[str]:
        """获取所有条目名称"""
        return [entry.name for entry in self.entries]

    def get_entry(self, name: str) -> EmotionEntry | None:
        """获取条目"""
        for entry in self.entries:
            if entry.name == name:
                return entry

    def match_entry(self, message: str) -> EmotionEntry | None:
        """匹配条目"""
        for entry in self.entries:
            for keyword in entry.keywords:
                if keyword in message:
                    return entry
