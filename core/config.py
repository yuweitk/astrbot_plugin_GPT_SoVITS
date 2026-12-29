from __future__ import annotations

import re
from collections.abc import Mapping, MutableMapping
from pathlib import Path, PureWindowsPath
from types import MappingProxyType, UnionType
from typing import Any, Union, get_args, get_origin, get_type_hints

from astrbot.api import logger
from astrbot.core.config.astrbot_config import AstrBotConfig
from astrbot.core.provider.provider import Provider
from astrbot.core.star.context import Context
from astrbot.core.utils.astrbot_path import (
    get_astrbot_plugin_data_path,
    get_astrbot_plugin_path,
)


class ConfigNode:
    _SCHEMA_CACHE: dict[type, dict[str, type]] = {}
    _FIELDS_CACHE: dict[type, set[str]] = {}

    @classmethod
    def _schema(cls) -> dict[str, type]:
        return cls._SCHEMA_CACHE.setdefault(cls, get_type_hints(cls))

    @classmethod
    def _fields(cls) -> set[str]:
        return cls._FIELDS_CACHE.setdefault(
            cls,
            {k for k in cls._schema() if not k.startswith("_")},
        )

    @staticmethod
    def _is_optional(tp: type) -> bool:
        if get_origin(tp) in (Union, UnionType):
            return type(None) in get_args(tp)
        return False

    def __init__(self, data: MutableMapping[str, Any]):
        object.__setattr__(self, "_data", data)
        object.__setattr__(self, "_children", {})
        for key, tp in self._schema().items():
            if key.startswith("_"):
                continue
            if key in data:
                continue
            if hasattr(self.__class__, key):
                continue
            if self._is_optional(tp):
                continue
            logger.warning(f"[config:{self.__class__.__name__}] miss key: {key}")

    def __getattr__(self, key: str) -> Any:
        if key in self._fields():
            value = self._data.get(key)
            tp = self._schema().get(key)

            if isinstance(tp, type) and issubclass(tp, ConfigNode):
                children: dict[str, ConfigNode] = self.__dict__["_children"]
                if key not in children:
                    if not isinstance(value, MutableMapping):
                        raise TypeError(
                            f"[config:{self.__class__.__name__}] is not dict"
                        )
                    children[key] = tp(value)
                return children[key]

            return value

        if key in self.__dict__:
            return self.__dict__[key]

        raise AttributeError(key)

    def __setattr__(self, key: str, value: Any) -> None:
        if key in self._fields():
            self._data[key] = value
            return
        object.__setattr__(self, key, value)

    def raw_data(self) -> Mapping[str, Any]:
        return MappingProxyType(self._data)

    def save_config(self) -> None:
        if not isinstance(self._data, AstrBotConfig):
            raise RuntimeError(
                f"{self.__class__.__name__}.save_config() only support AstrBotConfig"
            )
        self._data.save_config()


class AutoConfig(ConfigNode):
    only_llm_result: bool
    tts_prob: float
    max_msg_len: int


class ClientConfig(ConfigNode):
    base_url: str
    timeout: int


class ModelConfig(ConfigNode):
    gpt_path: str
    sovits_path: str


class JudgeConfig(ConfigNode):
    enabled_llm: bool
    provider_id: str


class TranslateConfig(ConfigNode):
    enabled: bool
    provider_id: str
    keep_text: bool
    text_template: str


class CacheConfig(ConfigNode):
    enabled: bool
    expire_hours: int
    path: str


class ScopeConfig(ConfigNode):
    mode: str
    deny_reply: str
    sessions: list[dict[str, Any]]


class AgentSilenceConfig(ConfigNode):
    """agent 任务期间的语音静音策略。"""

    enabled: bool
    mode: str
    window_seconds: int
    fallback_seconds: int
    log: bool


class SiliconFlowConfig(ConfigNode):
    """硅基流动 TTS（CosyVoice2-0.5B）配置。"""

    api_key: str
    base_url: str
    model: str
    voice: str
    response_format: str
    sample_rate: int
    speed: float
    gain: float
    timeout: int
    instruct_template: str


class EmotionMarkerConfig(ConfigNode):
    """LLM 情绪标记（参考 tts_emotion_router 的 [EMO:xxx] 思路）。"""

    enabled: bool
    tag: str
    prompt_hint: str


class PluginConfig(ConfigNode):
    enabled: bool
    provider: str
    auto: AutoConfig
    client: ClientConfig
    model: ModelConfig
    default_params: dict[str, Any]
    judge: JudgeConfig
    translate: TranslateConfig
    cache: CacheConfig
    scope: ScopeConfig
    agent_silence: AgentSilenceConfig
    siliconflow: SiliconFlowConfig
    emotion_marker: EmotionMarkerConfig
    entry_storage: list[dict[str, Any]]

    _plugin_name: str = "astrbot_plugin_GPT_SoVITS"

    def __init__(self, cfg: AstrBotConfig, context: Context):
        # 兼容旧配置：缺少 translate 段时补默认值，避免 ConfigNode 报错
        if not isinstance(cfg.get("translate"), MutableMapping):
            cfg["translate"] = {
                "enabled": True,
                "provider_id": "",
                "keep_text": True,
                "text_template": "{text}",
            }

        # 兼容旧配置：缺少 scope 段时补默认值，避免 ConfigNode 报错
        if not isinstance(cfg.get("scope"), MutableMapping):
            cfg["scope"] = {
                "mode": "blacklist",
                "deny_reply": "",
                "sessions": [],
            }

        # 兼容旧配置：缺少 agent_silence 段时补默认值
        if not isinstance(cfg.get("agent_silence"), MutableMapping):
            cfg["agent_silence"] = {
                "enabled": True,
                "mode": "turn",
                "window_seconds": 180,
                "fallback_seconds": 60,
                "log": True,
            }
        else:
            _as = cfg["agent_silence"]
            _as.setdefault("enabled", True)
            _as.setdefault("mode", "turn")
            _as.setdefault("window_seconds", 180)
            _as.setdefault("fallback_seconds", 60)
            _as.setdefault("log", True)

        # 兼容旧配置：TTS 引擎（gsv 本地 / siliconflow 硅基流动）
        cfg.setdefault("provider", "gsv")
        if not isinstance(cfg.get("siliconflow"), MutableMapping):
            cfg["siliconflow"] = {}
        _sf = cfg["siliconflow"]
        _sf.setdefault("api_key", "")
        _sf.setdefault("base_url", "https://api.siliconflow.cn/v1")
        _sf.setdefault("model", "FunAudioLLM/CosyVoice2-0.5B")
        _sf.setdefault("voice", "FunAudioLLM/CosyVoice2-0.5B:claire")
        _sf.setdefault("response_format", "wav")
        _sf.setdefault("sample_rate", 24000)
        _sf.setdefault("speed", 1.0)
        _sf.setdefault("gain", 0.0)
        _sf.setdefault("timeout", 60)
        _sf.setdefault("instruct_template", "用{emotion}的语气说")

        # 兼容旧配置：LLM 情绪标记
        if not isinstance(cfg.get("emotion_marker"), MutableMapping):
            cfg["emotion_marker"] = {}
        _em = cfg["emotion_marker"]
        _em.setdefault("enabled", True)
        _em.setdefault("tag", "EMO")
        _em.setdefault("prompt_hint", "")

        super().__init__(cfg)
        self.context = context

        self.data_dir = Path(get_astrbot_plugin_data_path()) / self._plugin_name
        self.plugin_dir = Path(get_astrbot_plugin_path()) / self._plugin_name

        self.model.gpt_path = self.normalize_path(self.model.gpt_path)
        self.model.sovits_path = self.normalize_path(self.model.sovits_path)
        self.default_params["ref_audio_path"] = self.normalize_path(
            self.default_params["ref_audio_path"]
        )
        self.cache.path = self.normalize_path(self.cache.path)

        self.builtin_entry_file = self.plugin_dir / "builtin_entry.yaml"

        self.audio_dir = (
            Path(self.cache.path) if self.cache.path else self.data_dir / "audio"
        )
        self.audio_dir.mkdir(parents=True, exist_ok=True)

        self.save_config()

    @staticmethod
    def normalize_path(p: str) -> str:
        if not p:
            return p
        path_text = p.strip()
        if not path_text:
            return path_text

        match = re.search(r"([A-Za-z]:[\\/].*)$", path_text)
        if match and PureWindowsPath(match.group(1)).is_absolute():
            return match.group(1)

        if PureWindowsPath(path_text).is_absolute():
            return path_text

        path = Path(path_text).expanduser()
        if path.is_absolute():
            return str(path)
        return str(path.resolve())

    def get_judge_provider(self, umo: str | None = None) -> Provider:
        provider = self.context.get_provider_by_id(
            self.judge.provider_id
        ) or self.context.get_using_provider(umo)

        if not isinstance(provider, Provider):
            raise RuntimeError("未找到可用的 LLM Provider")

        return provider

    def get_translate_provider(self, umo: str | None = None) -> Provider:
        provider = self.context.get_provider_by_id(
            self.translate.provider_id
        ) or self.context.get_using_provider(umo)

        if not isinstance(provider, Provider):
            raise RuntimeError("未找到可用的 LLM Provider")

        return provider
