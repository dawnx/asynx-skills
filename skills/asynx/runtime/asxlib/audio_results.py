"""Read WAV containers and MPEG Layer III frame headers without a decoder."""
from __future__ import annotations

from pathlib import Path
from typing import Any, BinaryIO

from .errors import AsxError


def _invalid() -> AsxError:
    return AsxError("音频文件格式无效或内容不完整，请用 wait 重新下载原任务，无需重新生成。", code="invalid_audio_file")


def _wav_info(source: BinaryIO, size: int) -> dict[str, Any]:
    header = source.read(12)
    end = int.from_bytes(header[4:8], "little") + 8
    if end != size or end < 44:
        raise _invalid()
    rate = channels = byte_rate = block_align = 0
    while source.tell() + 8 <= end:
        chunk = source.read(8)
        length = int.from_bytes(chunk[4:], "little")
        start = source.tell()
        if start + length > end:
            raise _invalid()
        if chunk[:4] == b"fmt ":
            if length < 16:
                raise _invalid()
            fmt = source.read(16)
            encoding = int.from_bytes(fmt[:2], "little")
            channels = int.from_bytes(fmt[2:4], "little")
            rate = int.from_bytes(fmt[4:8], "little")
            byte_rate = int.from_bytes(fmt[8:12], "little")
            block_align = int.from_bytes(fmt[12:14], "little")
            bits = int.from_bytes(fmt[14:16], "little")
            if encoding == 0xFFFE:
                # Python 3.12's gateway accepts only the PCM extensible subtype.
                # Inspect it here too so the Skill also works on Python 3.10.
                extension = source.read(24) if length >= 40 else b""
                if len(extension) != 24 or extension[8:] != bytes.fromhex("0100000000001000800000aa00389b71"):
                    raise _invalid()
            elif encoding != 1:
                raise _invalid()
            if not channels or not rate or not bits or block_align != channels * ((bits + 7) // 8) or byte_rate != rate * block_align:
                raise _invalid()
        elif chunk[:4] == b"data":
            # Like the gateway's wave reader, the first data chunk must follow
            # fmt and contain complete PCM frames; later chunks are metadata.
            if not byte_rate or not length or length % block_align:
                raise _invalid()
            return {"duration_seconds": length / byte_rate, "sample_rate": rate, "channels": channels}
        source.seek(start + length + length % 2)
    raise _invalid()


def _mp3_gapless(frame: bytes, version: int, channels: int) -> tuple[int | None, int] | None:
    """Read metadata without trusting it to replace the complete frame walk."""
    side_bytes = (17 if channels == 1 else 32) if version == 3 else (9 if channels == 1 else 17)
    cursor = 4 + side_bytes
    if frame[cursor:cursor + 4] not in {b"Xing", b"Info"}:
        return None
    cursor += 4
    if cursor + 4 > len(frame):
        raise _invalid()
    flags = int.from_bytes(frame[cursor:cursor + 4], "big")
    cursor += 4
    declared_frames = None
    for flag, length in ((1, 4), (2, 4), (4, 100), (8, 4)):
        if flags & flag:
            if cursor + length > len(frame):
                raise _invalid()
            if flag == 1:
                declared_frames = int.from_bytes(frame[cursor:cursor + length], "big")
            cursor += length
    padding = 0
    if frame[cursor:cursor + 4] in {b"LAME", b"Lavf", b"Lavc"}:
        if cursor + 24 > len(frame):
            raise _invalid()
        encoded = int.from_bytes(frame[cursor + 21:cursor + 24], "big")
        padding = (encoded >> 12) + (encoded & 4095)
    return declared_frames, padding


def _mp3_info(source: BinaryIO, size: int) -> dict[str, Any]:
    first = source.read(10)
    offset = 0
    if first[:3] == b"ID3":
        if len(first) < 10 or first[3] not in {2, 3, 4} or any(value & 128 for value in first[6:10]):
            raise _invalid()
        tag_size = sum(value << (7 * (3 - index)) for index, value in enumerate(first[6:10]))
        offset = 10 + tag_size + (10 if first[3] == 4 and first[5] & 16 else 0)
    frames = samples = rate = channels = 0
    gapless: tuple[int | None, int] | None = None
    metadata_samples = 0
    while offset + 4 <= size:
        source.seek(offset)
        header = source.read(4)
        # ID3v1 metadata can follow the MPEG frames.
        if header[:3] == b"TAG" and size - offset == 128:
            offset = size
            break
        bits = int.from_bytes(header, "big")
        version, layer = (bits >> 19) & 3, (bits >> 17) & 3
        bitrate_index, sample_index = (bits >> 12) & 15, (bits >> 10) & 3
        if bits >> 21 != 0x7FF or version == 1 or layer != 1 or bitrate_index in {0, 15} or sample_index == 3:
            raise _invalid()
        rates_table = (44100, 48000, 32000)
        frame_rate = rates_table[sample_index] // (1 if version == 3 else 2 if version == 2 else 4)
        frame_channels = 1 if (bits >> 6) & 3 == 3 else 2
        bitrates = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320) if version == 3 else (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
        length = (144000 if version == 3 else 72000) * bitrates[bitrate_index] // frame_rate + ((bits >> 9) & 1)
        if length < 4 or offset + length > size:
            raise _invalid()
        if frames and (frame_rate != rate or frame_channels != channels):
            raise _invalid()
        rate, channels = frame_rate, frame_channels
        frame_samples = 1152 if version == 3 else 576
        if not frames:
            source.seek(offset)
            frame = source.read(length)
            if len(frame) != length:
                raise _invalid()
            gapless = _mp3_gapless(frame, version, channels)
            metadata_samples = frame_samples if gapless is not None else 0
        samples += frame_samples
        frames += 1
        offset += length
    if not frames or offset != size:
        raise _invalid()
    if gapless is not None:
        declared_frames, padding = gapless
        if declared_frames is not None and declared_frames != frames - 1:
            raise _invalid()
        samples -= metadata_samples + padding
        if samples <= 0:
            raise _invalid()
    return {"duration_seconds": samples / rate, "sample_rate": rate, "channels": channels}


def audio_file_info(path: Path, header: bytes, size: int) -> dict[str, Any] | None:
    wav = len(header) >= 12 and header[:4] == b"RIFF" and header[8:12] == b"WAVE"
    mp3 = header.startswith(b"ID3") or (len(header) >= 2 and header[0] == 0xFF and header[1] & 0xE0 == 0xE0)
    if not wav and not mp3:
        return None
    with path.open("rb") as source:
        details = _wav_info(source, size) if wav else _mp3_info(source, size)
    return {"kind": "audio", "content_type": "audio/wav" if wav else "audio/mpeg", "extension": "wav" if wav else "mp3", **details}
