"""Small audio containers shared by the mock server and audio transport tests."""
import io
import wave


def silent_wav() -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setnchannels(1)
        output.setsampwidth(2)
        output.setframerate(16000)
        output.writeframes(bytes(3200))
    return buffer.getvalue()


WAV = silent_wav()
# Complete MPEG-1 Layer III frames for header/transport tests, not a decoded waveform.
MP3 = (b"\xff\xfb\x90\x00" + bytes(413)) * 4


def gapless_mp3(marker: bytes = b"Info", encoder: bytes = b"Lavf") -> bytes:
    """Four audio frames trimmed to 0.1 seconds, preceded by a metadata frame."""
    frame = bytearray(MP3[:417])
    fields = (
        marker + (15).to_bytes(4, "big")
        + (4).to_bytes(4, "big") + (5 * 417).to_bytes(4, "big")
        + bytes(100) + bytes(4)
        + encoder + bytes(17) + ((128 << 12) | 70).to_bytes(3, "big")
    )
    frame[36:36 + len(fields)] = fields
    return bytes(frame) + MP3


def audio_result(task_input: dict) -> tuple[bytes, str]:
    return (WAV, "audio/wav") if task_input.get("output_format", "").startswith("wav_") else (MP3, "audio/mpeg")
