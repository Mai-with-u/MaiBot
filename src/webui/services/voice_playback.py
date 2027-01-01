"""WebUI 回放用的 SILK V3 解码，保留聊天原件及其哈希。"""

from io import BytesIO

import pysilk
import wave

_SAMPLE_RATE = 24000
# 解码器每包写入 20 ms 的单声道 16 位 PCM，按解码后 64 MiB 限制单次回放的内存用量。
_MAX_PACKETS = 64 * 1024 * 1024 // (_SAMPLE_RATE // 50 * 2)


def silk_to_wav(data: bytes) -> bytes:
    """将腾讯或标准 SILK V3 转为单声道 16 位 PCM WAV。"""
    # 每个包以有符号小端长度开头。部分编码器用 -1 标记结束，不能把它作为包长传给解码器。
    offset = len(b"\x02#!SILK_V3") if data.startswith(b"\x02") else len(b"#!SILK_V3")
    packets = 0
    while offset < len(data):
        size = int.from_bytes(data[offset : offset + 2], "little", signed=True)
        if size == -1 and offset + 2 == len(data):
            data = data[:offset]
            break
        if size <= 0 or offset + 2 + size > len(data):
            raise ValueError(f"SILK 语音包长度无效: offset={offset}, size={size}")
        packets += 1
        if packets > _MAX_PACKETS:
            raise ValueError("SILK 语音解码后超过 64 MiB")
        offset += 2 + size

    pcm = BytesIO()
    try:
        pysilk.decode(BytesIO(data), pcm, _SAMPLE_RATE)
    except pysilk.SilkError as exc:
        raise ValueError(f"SILK 语音解码失败: {exc}") from exc
    if not pcm.tell():
        raise ValueError("SILK 语音没有可播放的音频帧")

    output = BytesIO()
    with wave.open(output, "wb") as audio:
        audio.setparams((1, 2, _SAMPLE_RATE, 0, "NONE", "not compressed"))
        audio.writeframes(pcm.getbuffer())
    return output.getvalue()
