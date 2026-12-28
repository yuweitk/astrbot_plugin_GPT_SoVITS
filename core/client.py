import asyncio
import time
from dataclasses import dataclass

from aiohttp import ClientError, ClientSession, ClientTimeout

from astrbot.api import logger

from .config import PluginConfig


@dataclass
class GSVRequestResult:
    ok: bool
    data: bytes | None = None
    error: str = ""
    text: str = ""
    file_path: str = ""

    @property
    def size(self) -> int:
        """音频数据大小（字节）"""
        return len(self.data) if self.data else 0

    @property
    def is_empty(self) -> bool:
        """是否无数据"""
        return self.size == 0

    def __bool__(self) -> bool:
        return self.ok and not self.is_empty


def _patch_streaming_wav(data: bytes) -> bytes:
    """给流式返回的 WAV 补上正确的长度字段。

    GPT-SoVITS 流式模式先吐一个 ``data`` 长度为 0 的 WAV 头，再持续跟
    PCM 数据（见服务端 ``wave_header_chunk``）。直接落盘的话，很多
    播放器/语音通道会按 0 长度当成空文件。这里把 RIFF 和 data 两个
    长度字段按实际字节数回填。
    """
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return data
    # "data" 子块通常在 36 字节处，稳妥起见在前 64 字节里找
    idx = data.find(b"data", 12, 64)
    if idx < 0 or idx + 8 > len(data):
        return data
    buf = bytearray(data)
    buf[idx + 4 : idx + 8] = (len(buf) - idx - 8).to_bytes(4, "little")
    buf[4:8] = (len(buf) - 8).to_bytes(4, "little")
    return bytes(buf)


class GSVApiClient:
    """
    API 层（HTTP 通信）
    """

    def __init__(self, config: PluginConfig):
        self.cfg = config.client
        self.base_url = self.cfg.base_url.rstrip("/")
        self.gpt_url = f"{self.base_url}/set_gpt_weights"
        self.sovits_url = f"{self.base_url}/set_sovits_weights"
        self.control_url = f"{self.base_url}/control"
        self.tts_url = f"{self.base_url}/tts"

        # total: 单次请求总时长上限（含合成耗时）
        # sock_connect: 建连超时，避免目标不可达时干等满 total
        self.session = ClientSession(
            timeout=ClientTimeout(total=self.cfg.timeout, sock_connect=5)
        )
        # 服务端是单 worker + 一把全局推理锁，并发发过去只会排队在服务端
        # 那侧锁上，排队时间还算进我方的 total 超时。客户端自己串行化，
        # 把排队控制在本地（且不计入 HTTP 超时）。
        self._tts_lock = asyncio.Lock()

    async def close(self):
        if self.session:
            await self.session.close()

    async def _request(
        self,
        url: str,
        *,
        params: dict | None = None,
        streaming: bool = False,
    ) -> GSVRequestResult:
        request_text = ""
        if params:
            request_text = str(params.get("text", ""))
            params = {
                k: str(v).lower() if isinstance(v, bool) else v
                for k, v in params.items()
            }

        timeout = (
            ClientTimeout(total=None, sock_connect=5, sock_read=self.cfg.timeout)
            if streaming
            else ClientTimeout(total=self.cfg.timeout, sock_connect=5)
        )

        try:
            async with self.session.get(url, params=params, timeout=timeout) as resp:
                if resp.status != 200:
                    detail = await resp.text()
                    return GSVRequestResult(
                        ok=False,
                        error=f"HTTP {resp.status}: {detail}",
                        text=request_text,
                    )

                if streaming:
                    chunks: list[bytes] = []
                    async for chunk in resp.content.iter_chunked(64 * 1024):
                        if chunk:
                            chunks.append(chunk)
                    data = _patch_streaming_wav(b"".join(chunks))
                else:
                    data = await resp.read()

                return GSVRequestResult(
                    ok=True,
                    data=data,
                    text=request_text,
                )

        except asyncio.TimeoutError as e:
            # TimeoutError 的 str() 是空串，直接 str(e) 会导致日志里只有
            # 一个空冒号，排查时看不到任何信息。
            msg = (
                f"请求超时（{self.cfg.timeout}s，文本 {len(request_text)} 字）"
                if not str(e)
                else str(e)
            )
            logger.error(f"[HTTP] 超时: {url} | {msg}")
            return GSVRequestResult(False, error=msg, text=request_text)

        except ClientError as e:
            logger.error(f"[HTTP] 请求失败: {url} | {e}")
            return GSVRequestResult(
                False, error=f"{type(e).__name__}: {e}", text=request_text
            )

        except Exception as e:
            logger.exception(f"[HTTP] 未知异常: {url}")
            return GSVRequestResult(
                False, error=f"{type(e).__name__}: {e}", text=request_text
            )

    async def set_gpt_weights(self, path: str) -> GSVRequestResult:
        return await self._request(
            self.gpt_url,
            params={"weights_path": path},
        )

    async def set_sovits_weights(self, path: str) -> GSVRequestResult:
        return await self._request(
            self.sovits_url,
            params={"weights_path": path},
        )

    async def tts(self, params: dict) -> GSVRequestResult:
        streaming = bool(params.get("streaming_mode"))
        # 本地串行：避免服务端排队时间被算进 HTTP 超时
        t0 = time.monotonic()
        async with self._tts_lock:
            waited = time.monotonic() - t0
            if waited > 1:
                logger.info(f"[HTTP] 排队等待 {waited:.1f}s 后开始 TTS 请求")
            return await self._request(
                self.tts_url,
                params=params,
                streaming=streaming,
            )

    async def restart(self) -> GSVRequestResult:
        return await self._request(
            self.control_url,
            params={"command": "restart"},
        )
