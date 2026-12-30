import time
from typing import Any

from astrbot.api import logger

from .client import GSVApiClient, GSVRequestResult
from .config import PluginConfig
from .local_data import LocalDataManager
from .siliconflow import SiliconFlowClient
from .wavutil import append_tail_silence, concat_wav_segments, squash_long_silences

import re

# 句子结束符（用于长文本分段）
_SENT_END_RE = re.compile(r"(?<=[。！？!?…])")


def split_text_for_tts(text: str, max_chars: int = 60) -> list[str]:
    """把日语长文本按句切成 <= max_chars 的小段（每段约 12 秒）。

    背景：CosyVoice2 单次生成很长的文本时，音频后段（约 80~90% 处）偶发
    「重音/杂音」的短促 glitch；切成短段逐段合成再拼接可以规避。
    max_chars <= 0 或文本不长 → 原样返回单段。
    """
    text = (text or "").strip()
    if not text:
        return []
    if max_chars <= 0 or len(text) <= max_chars:
        return [text]

    sentences = [s.strip() for s in _SENT_END_RE.split(text) if s.strip()]
    chunks: list[str] = []
    cur = ""
    for sent in sentences:
        # 单句过长：优先在顿号/逗号/空格处断开，再不行硬切
        while len(sent) > max_chars:
            cut = -1
            for sep in ("、", "，", ",", " "):
                idx = sent.rfind(sep, 0, max_chars)
                if idx > cut:
                    cut = idx
            cut = max_chars if cut <= 0 else cut + 1
            piece, sent = sent[:cut], sent[cut:]
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(piece)
        if len(cur) + len(sent) <= max_chars:
            cur += sent
        else:
            if cur:
                chunks.append(cur)
            cur = sent
    if cur:
        chunks.append(cur)
    return chunks or [text]

# 语速合法区间（超出会被钳制并打 warning）
GSV_SPEED_RANGE = (0.5, 2.0)     # 本地 GPT-SoVITS 的 speed_factor
SF_SPEED_RANGE = (0.25, 4.0)     # 硅基流动 /audio/speech 的 speed


def _to_positive_float(value: Any, default: float) -> float:
    """把配置值安全地转成正数；缺失 / 0 / 非法值回落到 default。"""
    try:
        num = float(value)
    except (TypeError, ValueError):
        return default
    return num if num > 0 else default


def _clamp_speed(speed: float, bounds: tuple[float, float], *, label: str) -> float:
    lo, hi = bounds
    if speed < lo:
        logger.warning(f"[TTS] 语速 {speed:.3f} 低于下限 {lo}（{label}），已钳制")
        return lo
    if speed > hi:
        logger.warning(f"[TTS] 语速 {speed:.3f} 高于上限 {hi}（{label}），已钳制")
        return hi
    return speed


def resolve_speed(
    base_speed: Any,
    multiplier: Any,
    bounds: tuple[float, float],
    *,
    label: str,
) -> tuple[float, float, float]:
    """统一语速计算：**最终语速 = 全局基准语速 × 情绪语速系数**。

    这是本次修复的核心（参考 emotion_router 的 speed_map 分层）：
    - 全局基准语速是唯一主旋钮（gsv: default_params.speed_factor，
      siliconflow: siliconflow.speed）；
    - 情绪条目只提供相对系数（1.0 = 不动），不再用绝对数值把全局旋钮盖掉；
    - 返回值 (最终语速, 基准语速, 系数)，方便日志和状态命令展示。
    """
    base = _to_positive_float(base_speed, 1.0)
    mult = _to_positive_float(multiplier, 1.0)
    final = _clamp_speed(base * mult, bounds, label=label)
    return round(final, 3), round(base, 3), round(mult, 3)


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

        multiplier = 1.0
        if extra_params:
            multiplier = extra_params.get("speed_factor", 1.0)
            # speed_factor 不再直接覆盖：它只是情绪语速系数，
            # 最终值 = 全局基准语速 × 系数，由 resolve_speed 统一计算。
            filtered_params = {
                k: v
                for k, v in extra_params.items()
                if k in params and k != "speed_factor"
            }
            params.update(filtered_params)
            logger.debug(f"已更新已有参数: {filtered_params}")

        speed, base, mult = resolve_speed(
            params.get("speed_factor", 1.0),
            multiplier,
            GSV_SPEED_RANGE,
            label="gsv speed_factor",
        )
        params["speed_factor"] = speed
        logger.debug(
            f"[GSV] 语速: {speed} = 全局基准 {base} × 情绪系数 {mult}"
        )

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
        # 最终语速 = 全局基准语速（siliconflow.speed）× 情绪语速系数
        speed, base_speed, mult = resolve_speed(
            getattr(sf, "speed", 1.0),
            extra.get("speed_factor", 1.0),
            SF_SPEED_RANGE,
            label="siliconflow speed",
        )
        logger.debug(
            f"[SF-TTS] 语速: {speed} = 全局基准 {base_speed} × 情绪系数 {mult}"
        )

        try:
            split_max = int(getattr(sf, "split_max_chars", 60))
        except (TypeError, ValueError):
            split_max = 60

        cache_params = {
            "provider": "siliconflow",
            "model": sf.model,
            "text": text,
            "voice": voice,
            "speed": speed,
            "media_type": sf.response_format or "wav",
            # 缓存版本位：加了 350ms 尾部留白后旧缓存（无留白）作废重新合成
            "tail_ms": 350,
            # 分段合成的段长也进缓存键（改段长要重新合成）
            "split_max": split_max,
            # 静音压缩版本位：加「压过长静音」后旧缓存作废
            "squash_ms": 350,
        }
        cached_audio = self.local_data.get_cached_audio(cache_params)
        if cached_audio:
            cache_path, cached_data = cached_audio
            logger.debug("命中缓存，跳过 TTS 请求")
            return GSVRequestResult(
                ok=True, data=cached_data, text=text, file_path=str(cache_path)
            )

        segments = split_text_for_tts(text, split_max)
        logger.debug(
            f"向硅基流动发起 TTS 请求: model={sf.model} voice={voice} "
            f"speed={speed} 文本长度={len(text)} 分段数={len(segments)}"
        )
        t0 = time.monotonic()
        if len(segments) <= 1:
            result = await self.sf_client.tts(text, voice=voice, speed=speed)
        else:
            # 长文本：按句分段逐段合成，再拼回一条（规避长音频后段的偶发重音/杂音）
            logger.info(
                f"[SF-TTS] 长文本分段合成: {len(text)} 字 → {len(segments)} 段"
                f"（{', '.join(str(len(s)) for s in segments)} 字）"
            )
            parts: list[bytes] = []
            failed = None
            for seg in segments:
                r = await self.sf_client.tts(seg, voice=voice, speed=speed)
                if not bool(r):
                    failed = r
                    break
                parts.append(r.data or b"")
            if failed is not None:
                result = failed
            else:
                merged = concat_wav_segments(parts, gap_ms=250)
                if merged:
                    result = GSVRequestResult(ok=True, data=merged, text=text)
                else:
                    result = GSVRequestResult(
                        ok=False, error="分段音频拼接失败", text=text
                    )
        elapsed = time.monotonic() - t0

        if bool(result):
            # 分段拼接后的中间空白会叠得很长（段尾自然静音 + 拼接 gap + 段首静音，
            # 实测偶发 4~5s）：统一把「超过 350ms 的静音段」压到 350ms（只压静音不动语音）
            squashed, sinfo = squash_long_silences(result.data or b"")
            if sinfo.get("squashed"):
                result.data = squashed
                logger.info(
                    f"[SF-TTS] 压缩过长静音: -{sinfo['removed_ms'] / 1000:.1f}s"
                    f"（{sinfo['before_ms'] / 1000:.1f}s → {sinfo['after_ms'] / 1000:.1f}s）"
                )
            # 结尾静音只有 0.1~0.2s，听感像话没说完就断了：统一补 350ms 收尾留白（只补不削）
            result.data = append_tail_silence(result.data or b"")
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
