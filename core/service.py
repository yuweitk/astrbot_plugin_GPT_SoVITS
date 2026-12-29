import time
from typing import Any

from astrbot.api import logger

from .client import GSVApiClient, GSVRequestResult
from .config import PluginConfig
from .local_data import LocalDataManager
from .siliconflow import SiliconFlowClient


class GPTSoVITSService:
    def __init__(
        self,
        config: PluginConfig,
        client: GSVApiClient,
        local_data: LocalDataManager,
        sf_client: SiliconFlowClient | None = None,
    ):
        self.plugin_cfg = config
        self.cfg = config.model
        self.default_params = config.default_params
        self.client = client
        self.sf_client = sf_client
        self.local_data = local_data
        self.provider = (getattr(config, "provider", "") or "gsv").strip().lower()

    async def load_model(self):
        if self.provider == "siliconflow":
            logger.info("[GSV] provider=siliconflow，跳过本地 GPT-SoVITS 模型加载")
            return
        if self.cfg.gpt_path:
            result = await self.client.set_gpt_weights(self.cfg.gpt_path)
            if result.ok:
                logger.info(f"GPT 模型已加载: {self.cfg.gpt_path}")
            else:
                logger.error(f"GPT 模型加载失败: {result.error}")

        if self.cfg.sovits_path:
            result = await self.client.set_sovits_weights(self.cfg.sovits_path)
            if result.ok:
                logger.info(f"SoVITS 模型已加载: {self.cfg.sovits_path}")
            else:
                logger.error(f"SoVITS 模型加载失败: {result.error}")

    async def inference(
        self,
        text: str,
        extra_params: dict[str, Any] | None = None,
    ) -> GSVRequestResult:
        """TTS 推理"""
        # 空文本必须显式拦截：default_params 里带着模板文本，
        # 若直接沿用会把模板内容合成出去（曾导致每次都发同一句短语音）。
        if not text or not text.strip():
            logger.warning("TTS 推理被跳过: 合成文本为空")
            return GSVRequestResult(ok=False, error="合成文本为空，已跳过")

        if self.provider == "siliconflow":
            return await self._inference_siliconflow(text, extra_params)
        return await self._inference_gsv(text, extra_params)

    async def _inference_gsv(
        self,
        text: str,
        extra_params: dict[str, Any] | None = None,
    ) -> GSVRequestResult:
        params = self.default_params.copy()
        params["text"] = text

        if extra_params:
            filtered_params = {
                k: v for k, v in extra_params.items() if k in params
            }
            params.update(filtered_params)
            logger.debug(f"已更新已有参数: {filtered_params}")

        cached_audio = self.local_data.get_cached_audio(params)
        if cached_audio:
            cache_path, cached_data = cached_audio
            logger.debug("命中缓存，跳过 TTS 请求")
            return GSVRequestResult(
                ok=True,
                data=cached_data,
                text=str(params.get("text", "")),
                file_path=str(cache_path),
            )

        logger.debug(f"向 GSV 发起 TTS 请求，参数: {params}")
        t0 = time.monotonic()
        result = await self.client.tts(params)
        elapsed = time.monotonic() - t0

        if bool(result):
            cache_path = self.local_data.save_audio(result.data, params)
            if cache_path:
                result.file_path = str(cache_path)
            logger.info(
                f"TTS 合成完成: {len(text)} 字 -> {result.size / 1024:.0f} KB, 耗时 {elapsed:.1f}s"
            )
        else:
            logger.error(
                f"TTS 推理失败: {result.error or '未知错误'}"
                f"（{len(text)} 字, 耗时 {elapsed:.1f}s, 超时设置 {self.client.cfg.timeout}s）"
            )

        return result

    async def _inference_siliconflow(
        self,
        text: str,
        extra_params: dict[str, Any] | None = None,
    ) -> GSVRequestResult:
        if self.sf_client is None:
            return GSVRequestResult(ok=False, error="硅基流动客户端未初始化", text=text)

        sf = self.plugin_cfg.siliconflow
        extra = extra_params or {}
        voice = str(extra.get("voice") or sf.voice or "").strip()
        try:
            speed = float(extra.get("speed") or sf.speed or 1.0)
        except (TypeError, ValueError):
            speed = 1.0
        instruct = str(extra.get("instruct") or "").strip()

        cache_params = {
            "provider": "siliconflow",
            "model": sf.model,
            "text": text,
            "voice": voice,
            "speed": speed,
            "instruct": instruct,
            "media_type": sf.response_format or "wav",
        }
        cached_audio = self.local_data.get_cached_audio(cache_params)
        if cached_audio:
            cache_path, cached_data = cached_audio
            logger.debug("命中缓存，跳过 TTS 请求")
            return GSVRequestResult(
                ok=True, data=cached_data, text=text, file_path=str(cache_path)
            )

        logger.debug(
            f"向硅基流动发起 TTS 请求: model={sf.model} voice={voice} "
            f"speed={speed} instruct={instruct!r} 文本长度={len(text)}"
        )
        t0 = time.monotonic()
        result = await self.sf_client.tts(text, voice=voice, speed=speed, instruct=instruct)
        elapsed = time.monotonic() - t0

        if bool(result):
            cache_path = self.local_data.save_audio(result.data, cache_params)
            if cache_path:
                result.file_path = str(cache_path)
            logger.info(
                f"[SF-TTS] 合成完成: {len(text)} 字 -> {result.size / 1024:.0f} KB, 耗时 {elapsed:.1f}s"
            )
        else:
            logger.error(
                f"[SF-TTS] 推理失败: {result.error or '未知错误'}"
                f"（{len(text)} 字, 耗时 {elapsed:.1f}s, 超时设置 {sf.timeout}s）"
            )
        return result

    async def restart(self):
        if self.provider == "siliconflow":
            logger.info("[GSV] provider=siliconflow，无需重启本地 GPT-SoVITS")
            return
        result = await self.client.restart()
        if not result.ok:
            logger.error(f"重启失败: {result.error}")
