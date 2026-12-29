"""硅基流动 TTS 客户端（CosyVoice2-0.5B，OpenAI 兼容 /audio/speech）。"""

from __future__ import annotations

from aiohttp import ClientError, ClientSession, ClientTimeout

from astrbot.api import logger

from .client import GSVRequestResult
from .config import PluginConfig


class SiliconFlowClient:
    def __init__(self, config: PluginConfig):
        self.cfg = config.siliconflow
        self.base_url = (self.cfg.base_url or "https://api.siliconflow.cn/v1").rstrip("/")
        self.url = f"{self.base_url}/audio/speech"
        self.session = ClientSession(
            timeout=ClientTimeout(total=self.cfg.timeout, sock_connect=5)
        )

    async def close(self):
        if self.session:
            await self.session.close()

    async def tts(
        self,
        text: str,
        *,
        voice: str = "",
        speed: float = 1.0,
        instruct: str = "",
    ) -> GSVRequestResult:
        if not self.cfg.api_key:
            return GSVRequestResult(ok=False, error="硅基流动 API Key 未配置", text=text)

        voice = (voice or self.cfg.voice or "").strip()
        if not voice:
            return GSVRequestResult(ok=False, error="未配置硅基流动 voice", text=text)

        content = f"{instruct}<|endofprompt|>{text}" if instruct else text
        payload = {
            "model": self.cfg.model,
            "input": content,
            "voice": voice,
            "response_format": self.cfg.response_format,
            "sample_rate": int(self.cfg.sample_rate),
            "speed": float(speed),
            "gain": float(self.cfg.gain),
            "stream": False,
        }
        headers = {
            "Authorization": f"Bearer {self.cfg.api_key}",
            "Content-Type": "application/json",
        }
        try:
            async with self.session.post(self.url, json=payload, headers=headers) as resp:
                if resp.status != 200:
                    detail = await resp.text()
                    logger.error(f"[SF-TTS] HTTP {resp.status}: {detail[:300]}")
                    return GSVRequestResult(
                        ok=False, error=f"HTTP {resp.status}: {detail[:300]}", text=text
                    )
                data = await resp.read()
                if not data:
                    return GSVRequestResult(ok=False, error="硅基流动返回音频为空", text=text)
                return GSVRequestResult(ok=True, data=data, text=text)
        except ConnectionError as e:
            logger.error(f"[SF-TTS] 请求失败: {e}")
            return GSVRequestResult(ok=False, error=f"连接失败: {e}", text=text)
        except ClientError as e:
            logger.error(f"[SF-TTS] 请求失败: {e}")
            return GSVRequestResult(
                ok=False, error=f"{type(e).__name__}: {e}", text=text
            )
        except Exception as e:
            logger.exception("[SF-TTS] 未知异常")
            return GSVRequestResult(
                ok=False, error=f"{type(e).__name__}: {e}", text=text
            )
