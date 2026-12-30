"""WAV 小工具：给硅基流动 CosyVoice2 的合成结果补一点「收尾留白」。

只补不回削：
- 实测 CosyVoice2 返回的音频末尾静音只有 0.1~0.2s（有时为 0），听起来像话没说完就断了；
- 这里在末尾追加固定 350ms 静音（与 emotion_router 处理 CosyVoice 的做法一致）；
- 顺带把硅基流动流式返回的坏 WAV 头（RIFF/data size 是 0xFFFFFFxx）重写为标准长度。
"""

from __future__ import annotations

import array
import struct

DEFAULT_TAIL_MS = 350


def _parse_pcm16_wav(data: bytes):
    """返回 (channels, sample_rate, bits, pcm_bytes)，不是 PCM16 WAV 返回 None。"""
    if len(data) < 44 or data[:4] != b"RIFF" or data[8:12] != b"WAVE":
        return None
    i = 12
    fmt = None
    pcm = None
    while i + 8 <= len(data):
        cid = data[i : i + 4]
        size = struct.unpack("<I", data[i + 4 : i + 8])[0]
        if cid == b"fmt ":
            fmt = data[i + 8 : i + 8 + size]
        elif cid == b"data":
            # 流式返回时 data size 字段是坏值，直接取到文件尾
            pcm = data[i + 8 :]
            break
        i += 8 + size + (size & 1)
    if fmt is None or pcm is None:
        return None
    try:
        audio_fmt, ch, sr, _br, _ba, bits = struct.unpack("<HHIIHH", fmt[:16])
    except struct.error:
        return None
    if audio_fmt != 1 or bits != 16 or ch < 1 or sr <= 0:
        return None
    return ch, sr, bits, pcm


def _build_wav(pcm: bytes, ch: int, sr: int, bits: int) -> bytes:
    block_align = ch * bits // 8
    header = (
        b"RIFF"
        + struct.pack("<I", 36 + len(pcm))
        + b"WAVE"
        + b"fmt "
        + struct.pack("<IHHIIHH", 16, 1, ch, sr, sr * block_align, block_align, bits)
        + b"data"
        + struct.pack("<I", len(pcm))
    )
    return header + pcm


def append_tail_silence(data: bytes, ms: int = DEFAULT_TAIL_MS) -> bytes:
    """在 WAV 末尾追加 ms 毫秒静音（重写标准 WAV 头）。解析失败原样返回。"""
    parsed = _parse_pcm16_wav(data)
    if parsed is None:
        return data
    ch, sr, bits, pcm = parsed
    if len(pcm) % 2:  # 16bit 采样对齐
        pcm = pcm[:-1]
    frames = round(sr * max(0, ms) / 1000)
    silence = b"\x00" * frames * ch * (bits // 8)
    return _build_wav(pcm + silence, ch, sr, bits)


def concat_wav_segments(parts: list[bytes], gap_ms: int = 350) -> bytes:
    """把多段 PCM16 WAV 拼成一段标准 WAV，段与段之间插 gap_ms 静音。

    分段合成（长文本按句切段）后用这个拼回一条语音。
    解析失败的段会被跳过；全部失败返回 b""。
    """
    base = None
    pcm_chunks: list[bytes] = []
    for part in parts:
        parsed = _parse_pcm16_wav(part)
        if parsed is None:
            continue
        ch, sr, bits, pcm = parsed
        if len(pcm) % 2:
            pcm = pcm[:-1]
        if base is None:
            base = (ch, sr, bits)
        elif base != (ch, sr, bits):
            # 同模型同参数下不会出现；格式不一致直接跳过避免拼出坏音频
            continue
        if pcm_chunks and gap_ms > 0:
            frames = round(sr * gap_ms / 1000)
            pcm_chunks.append(b"\x00" * frames * ch * (bits // 8))
        pcm_chunks.append(pcm)
    if base is None or not pcm_chunks:
        return b""
    ch, sr, bits = base
    return _build_wav(b"".join(pcm_chunks), ch, sr, bits)


def squash_long_silences(
    data: bytes,
    *,
    max_ms: int = 350,
    threshold_ratio: float = 0.02,
    abs_floor: int = 150,
    frame_ms: int = 20,
) -> tuple[bytes, dict]:
    """把「过长的静音段」压到 max_ms 以内（只动静音，不碰语音）。

    分段合成拼接后中间空白会叠得很长（段尾自然静音 + 拼接 gap + 段首静音，
    实测偶发 4~5s）；这里把任何超过 max_ms 的静音段统一压到 max_ms。
    返回 (处理后的 wav, 诊断信息)。解析失败原样返回。
    """
    parsed = _parse_pcm16_wav(data)
    if parsed is None:
        return data, {"squashed": False, "reason": "not_pcm16_wav"}
    ch, sr, bits, pcm = parsed
    frame_bytes = max(1, sr * frame_ms // 1000) * ch * (bits // 8)
    n_frames = len(pcm) // frame_bytes
    if n_frames <= 0:
        return data, {"squashed": False, "reason": "empty_pcm"}

    import array
    samples = array.array("h")
    samples.frombytes(pcm[: n_frames * frame_bytes])
    peak = max((abs(v) for v in samples), default=0)
    threshold = max(int(peak * threshold_ratio), abs_floor)
    per_frame = frame_bytes // 2

    silent = []
    for idx in range(n_frames):
        base = idx * per_frame
        chunk = samples[base : base + per_frame]
        rms = (sum(v * v for v in chunk) / per_frame) ** 0.5 if per_frame else 0
        silent.append(rms <= threshold)

    max_frames = max(1, max_ms // frame_ms)
    kept: list[bytes] = []
    removed_ms = 0
    i = 0
    while i < n_frames:
        if not silent[i]:
            kept.append(pcm[i * frame_bytes : (i + 1) * frame_bytes])
            i += 1
            continue
        j = i
        while j < n_frames and silent[j]:
            j += 1
        run = j - i
        keep = run if run <= max_frames else max_frames
        if run > keep:
            removed_ms += (run - keep) * frame_ms
        kept.append(pcm[i * frame_bytes : (i + keep) * frame_bytes])
        i = j

    out_pcm = b"".join(kept)
    if not removed_ms:
        return data, {"squashed": False, "removed_ms": 0}
    return _build_wav(out_pcm, ch, sr, bits), {
        "squashed": True,
        "removed_ms": removed_ms,
        "before_ms": n_frames * frame_ms,
        "after_ms": n_frames * frame_ms - removed_ms,
    }
