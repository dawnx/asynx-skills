from __future__ import annotations

import base64
import binascii
import importlib
import io
import math
import re
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import uploads
from .constants import (
    COMPACT_REFERENCE_DIMENSION,
    COMPACT_REFERENCE_PIXELS,
    COMPACT_REFERENCE_WEBP_QUALITY,
    MAX_MASK_BYTES,
    MAX_REFERENCE_BYTES,
    MAX_REFERENCE_DIMENSION,
    MAX_REFERENCE_IMAGES,
    MAX_REFERENCE_PIXELS,
    MAX_REFERENCE_SOURCE_BYTES,
    MAX_REFERENCE_TOTAL_BYTES,
    MAX_SAFE_IMAGE_PIXELS,
    REFERENCE_WEBP_QUALITY,
)
from .dependencies import missing_pillow
from .errors import AsxError

_DATA_URL = re.compile(
    r"\Adata:(?P<mime>image/[A-Za-z0-9][A-Za-z0-9.+-]*);base64,(?P<data>.+)\Z",
    re.IGNORECASE | re.DOTALL,
)
_SUPPORTED_FORMATS = {"PNG": "image/png", "JPEG": "image/jpeg", "WEBP": "image/webp"}
_MAX_BASE64_SOURCE_CHARACTERS = ((MAX_REFERENCE_SOURCE_BYTES + 2) // 3) * 4
_EXIF_ORIENTATION = 0x0112


@dataclass(frozen=True, slots=True)
class PreparedImage:
    # A remote URL, or the upload token of a prepared local image.
    source: str
    content_type: str | None
    size_bytes: int | None
    width: int | None
    height: int | None
    normalized: bool
    original_size: tuple[int, int] | None = None


def _pillow() -> tuple[Any, Any, Any]:
    try:
        image_module: Any = importlib.import_module("PIL.Image")
        image_ops: Any = importlib.import_module("PIL.ImageOps")
        unidentified = importlib.import_module("PIL").UnidentifiedImageError
    except (ImportError, AttributeError) as exc:
        raise missing_pillow() from exc
    return image_module, image_ops, unidentified


def _validated_remote_url(value: str) -> str:
    if value != value.strip() or len(value) > 2048 or any(char.isspace() for char in value):
        raise AsxError("素材链接无效，请提供完整的 HTTP(S) 链接，不可包含空格、账号密码或 # 片段。", code="invalid_image_url")
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError as exc:
        raise AsxError("素材链接无效，请检查域名和端口后重试。", code="invalid_image_url") from exc
    if (
        parts.scheme.lower() not in {"http", "https"}
        or not parts.hostname
        or parts.username is not None
        or parts.password is not None
        or parts.fragment
    ):
        raise AsxError("素材链接无效，请提供完整的 HTTP(S) 链接，不可包含空格、账号密码或 # 片段。", code="invalid_image_url")
    return value


def _read_source(value: str, *, max_bytes: int) -> tuple[bytes, str | None]:
    if uploads.is_token(value):
        # An image prepared earlier, read back from a stored request.
        return uploads.read(value), None
    match = _DATA_URL.fullmatch(value)
    if match is not None:
        encoded = match.group("data")
        max_characters = ((max_bytes + 2) // 3) * 4
        if len(encoded) > min(_MAX_BASE64_SOURCE_CHARACTERS, max_characters + 4):
            raise AsxError(f"图片文件为空或超过 {max_bytes / (1024 * 1024):g} MiB，请使用较小的有效图片。", code="reference_image_too_large")
        try:
            data = base64.b64decode(encoded, validate=True)
        except (ValueError, binascii.Error) as exc:
            raise AsxError("图片编码无效，请重新提供图片，或直接使用本地图片文件。", code="invalid_base64_image") from exc
        if not data or len(data) > max_bytes:
            raise AsxError(f"图片文件为空或超过 {max_bytes / (1024 * 1024):g} MiB，请使用较小的有效图片。", code="reference_image_too_large")
        return data, match.group("mime").lower()

    path = Path(value).expanduser()
    if not path.is_file():
        raise AsxError(f"图片文件不存在，请检查路径：{path}", code="image_not_found")
    try:
        size = path.stat().st_size
        if size <= 0 or size > max_bytes:
            raise AsxError(f"图片文件为空或超过 {max_bytes / (1024 * 1024):g} MiB，请使用较小的有效图片。", code="reference_image_too_large")
        return path.read_bytes(), None
    except AsxError:
        raise
    except OSError as exc:
        raise AsxError(f"图片读取失败，请检查文件是否可访问：{path}", code="image_read_failed") from exc


def _decoded_image(data: bytes) -> tuple[Any, str, int]:
    image_module, image_ops, unidentified = _pillow()
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", image_module.DecompressionBombWarning)
            with image_module.open(io.BytesIO(data)) as verified:
                # Apply the input budget before decoding, without changing Pillow's
                # process-wide threshold for later 8K output inspection.
                width, height = verified.size
                if width <= 0 or height <= 0 or width * height > MAX_SAFE_IMAGE_PIXELS:
                    raise AsxError("图片像素过多，无法处理；请降低分辨率后重试。", code="image_pixel_limit_exceeded")
                verified.verify()
            with image_module.open(io.BytesIO(data)) as source:
                frame_count = int(getattr(source, "n_frames", 1))
                if frame_count != 1:
                    raise AsxError(
                        "不支持动画或多帧图片，请选取一帧保存为静态图片。",
                        code="animated_image_not_supported",
                    )
                source.load()
                content_type = _SUPPORTED_FORMATS.get((source.format or "").upper())
                if content_type is None:
                    raise AsxError(
                        "图片需为 PNG、JPEG 或 WebP 格式，请转换格式后重试。",
                        code="unsupported_image_format",
                    )
                oriented = image_ops.exif_transpose(source)
                oriented.load()
                image = oriented.copy()
    except AsxError:
        raise
    except (image_module.DecompressionBombError, image_module.DecompressionBombWarning) as exc:
        raise AsxError("图片像素过多，无法处理；请降低分辨率后重试。", code="image_pixel_limit_exceeded") from exc
    except (unidentified, EOFError, OSError, SyntaxError, ValueError) as exc:
        raise AsxError("无法解析图片内容，请确认文件可正常打开，或重新导出图片。", code="invalid_image_content") from exc
    return image, content_type, frame_count


def _webp(
    image: Any, *, max_dimension: int, max_pixels: int, quality: int | None
) -> tuple[bytes, int, int]:
    """Fit the image within the bounds; ``quality`` None encodes losslessly."""
    image_module, _image_ops, _unidentified = _pillow()
    width, height = image.size
    scale = min(
        1.0,
        max_dimension / max(width, height),
        math.sqrt(max_pixels / (width * height)),
    )
    # Round down: rounding to nearest can land a few pixels over the limit.
    target_width = max(1, math.floor(width * scale))
    target_height = max(1, math.floor(height * scale))
    prepared = (
        image.resize((target_width, target_height), image_module.Resampling.LANCZOS)
        if (target_width, target_height) != (width, height)
        else image.copy()
    )
    has_alpha = "A" in prepared.getbands() or "transparency" in prepared.info
    if prepared.mode not in {"RGB", "RGBA"}:
        prepared = prepared.convert("RGBA" if has_alpha else "RGB")
    output = io.BytesIO()
    if quality is None:
        prepared.save(output, format="WEBP", lossless=True, quality=50, method=2)
    else:
        prepared.save(output, format="WEBP", quality=quality, method=4)
    return output.getvalue(), target_width, target_height


def _rotated_by_metadata(data: bytes) -> bool:
    """Whether the file only shows upright after applying its EXIF orientation."""
    image_module, _image_ops, _unidentified = _pillow()
    with image_module.open(io.BytesIO(data)) as source:
        return source.getexif().get(_EXIF_ORIENTATION, 1) != 1


def prepare_image(
    value: str, *, keep_original: bool = False, max_bytes: int = MAX_REFERENCE_BYTES
) -> PreparedImage:
    """Upload a local image unchanged whenever the service can take it as it is.

    A model re-reads every pixel it is given, so each lossy pass or downscale of
    an image that is edited again and again compounds into a visible blur. Only
    an image beyond the limits, or one whose orientation lives in metadata, is
    re-encoded: losslessly at full size if that fits ``max_bytes``, and lossy
    only when nothing lossless fits.
    """
    if value.casefold().startswith(("http://", "https://")):
        return PreparedImage(_validated_remote_url(value), None, None, None, None, False)
    data, _declared_type = _read_source(value, max_bytes=MAX_REFERENCE_SOURCE_BYTES)
    image, content_type, _frame_count = _decoded_image(data)
    width, height = image.size
    fits = max(width, height) <= MAX_REFERENCE_DIMENSION and width * height <= MAX_REFERENCE_PIXELS
    if keep_original:
        if len(data) > max_bytes or not fits:
            raise AsxError(
                "原图大小或分辨率超出上传限制；请允许脚本自动处理（移除 --keep-reference-original），或使用较小的图片。",
                code="reference_image_requires_normalization",
            )
        return PreparedImage(uploads.stage(data), content_type, len(data), width, height, False)
    if fits and len(data) <= max_bytes and not _rotated_by_metadata(data):
        return PreparedImage(
            uploads.stage(data), content_type, len(data), width, height, False, (width, height)
        )
    for max_dimension, max_pixels, quality in (
        (MAX_REFERENCE_DIMENSION, MAX_REFERENCE_PIXELS, None),
        (MAX_REFERENCE_DIMENSION, MAX_REFERENCE_PIXELS, REFERENCE_WEBP_QUALITY),
        (COMPACT_REFERENCE_DIMENSION, COMPACT_REFERENCE_PIXELS, COMPACT_REFERENCE_WEBP_QUALITY),
    ):
        normalized, target_width, target_height = _webp(
            image, max_dimension=max_dimension, max_pixels=max_pixels, quality=quality
        )
        if len(normalized) <= max_bytes:
            return PreparedImage(
                uploads.stage(normalized),
                "image/webp",
                len(normalized),
                target_width,
                target_height,
                True,
                (width, height),
            )
    raise AsxError(
        "参考图压缩后仍超出上传限制，请降低原图分辨率、减少图片数量或使用较小的图片。",
        code="reference_image_normalization_failed",
    )


def prepare_mask(value: str, *, source: PreparedImage | None) -> PreparedImage:
    if value.casefold().startswith(("http://", "https://")):
        return PreparedImage(_validated_remote_url(value), None, None, None, None, False)
    data, _declared_type = _read_source(value, max_bytes=MAX_MASK_BYTES)
    image, content_type, _frame_count = _decoded_image(data)
    if content_type != "image/png":
        raise AsxError("编辑蒙版（Mask）须为 PNG 格式，请转换格式后重试。", code="invalid_image_mask")
    width, height = image.size
    if (
        len(data) > MAX_MASK_BYTES
        or max(width, height) > MAX_REFERENCE_DIMENSION
        or width * height > MAX_REFERENCE_PIXELS
    ):
        raise AsxError("编辑蒙版（Mask）的大小或分辨率超出限制，请缩小后重试。", code="invalid_image_mask")
    alpha = image.convert("RGBA").getchannel("A")
    minimum, maximum = alpha.getextrema()
    if minimum == maximum == 255:
        # Some models read black/white intensity rather than transparency.
        # Accept grayscale pixels even when exported as RGB or opaque RGBA,
        # but retain the original bytes and leave their meaning to the model.
        red, green, blue = image.convert("RGB").split()
        if red != green or green != blue:
            raise AsxError(
                "不透明蒙版（Mask）须为黑白或灰度 PNG，请按模型说明导出。",
                code="invalid_image_mask",
            )
    elif minimum != 0 or maximum != 255:
        raise AsxError(
            "透明蒙版（Mask）须同时包含完全透明和完全不透明的区域，请检查蒙版文件。",
            code="invalid_image_mask",
        )
    if source and source.width and source.height:
        if width > source.width or height > source.height:
            raise AsxError("编辑蒙版（Mask）的宽高不能超过处理后的原图，请调整蒙版尺寸。", code="invalid_image_mask")
        aspect_delta = abs(width * source.height - height * source.width)
        if aspect_delta > max(source.width, source.height):
            raise AsxError("编辑蒙版（Mask）的画幅比例须与原图一致，请调整后重试。", code="invalid_image_mask")
    return PreparedImage(uploads.stage(data), "image/png", len(data), width, height, False)


def _is_remote(value: str) -> bool:
    return value.casefold().startswith(("http://", "https://"))


def prepare_inputs(
    references: list[str],
    *,
    mask: str | None,
    keep_original: bool,
    source_sizes: list[tuple[int, int] | None] | None = None,
    prepared_bytes: list[int] | None = None,
) -> tuple[list[str], str | None]:
    """Prepare references and mask; ``prepared_bytes`` receives the size of each local one."""
    if len(references) > MAX_REFERENCE_IMAGES:
        raise AsxError(
            f"最多可传入 {MAX_REFERENCE_IMAGES} 张图片，请减少输入图片。",
            code="too_many_images",
        )
    # Share the task's byte limit among the local images, so originals that fit
    # alone but not together are re-encoded rather than refused.
    mask_bytes = len(_read_source(mask, max_bytes=MAX_MASK_BYTES)[0]) if mask and not _is_remote(mask) else 0
    local_count = sum(1 for value in references if not _is_remote(value))
    budget = min(
        MAX_REFERENCE_BYTES,
        max(1, (MAX_REFERENCE_TOTAL_BYTES - mask_bytes) // max(1, local_count)),
    )
    prepared = [
        prepare_image(value, keep_original=keep_original, max_bytes=budget) for value in references
    ]
    if source_sizes is not None:
        source_sizes.extend(
            item.original_size or ((item.width, item.height) if item.width and item.height else None)
            for item in prepared
        )
    prepared_mask = prepare_mask(mask, source=prepared[0] if prepared else None) if mask else None
    sizes = [item.size_bytes or 0 for item in (*prepared, *([prepared_mask] if prepared_mask else []))]
    if prepared_bytes is not None:
        prepared_bytes.extend(sizes)
    total_bytes = sum(sizes)
    if total_bytes > MAX_REFERENCE_TOTAL_BYTES:
        raise AsxError(
            "本地图片与蒙版处理后的总大小超过 20 MiB，请减少图片数量或缩小图片。",
            code="reference_images_total_too_large",
        )
    return [item.source for item in prepared], prepared_mask.source if prepared_mask else None


def prepare_markup(value: str, original: str, *, keep_original: bool) -> PreparedImage:
    """Resize the transparent annotation with the same geometry as its source."""
    if value.casefold().startswith(("http://", "https://")) or original.casefold().startswith(("http://", "https://")):
        raise AsxError("Markup 需要本地原图和透明 PNG 标注，以核对尺寸并同步缩放。", code="invalid_image_markup")
    data, _mime = _read_source(value, max_bytes=MAX_MASK_BYTES)
    layer, content_type, _frames = _decoded_image(data)
    raw, _mime = _read_source(original, max_bytes=MAX_REFERENCE_SOURCE_BYTES)
    source, _mime, _frames = _decoded_image(raw)
    if content_type != "image/png" or layer.size != source.size or ("A" not in layer.getbands() and "transparency" not in layer.info):
        raise AsxError("Markup 须为与原图尺寸一致、包含透明通道的 PNG。", code="invalid_image_markup")
    prepared = prepare_image(original, keep_original=keep_original)
    layer = layer.convert("RGBA")
    if prepared.width and prepared.height and layer.size != (prepared.width, prepared.height):
        image_module, _ops, _unidentified = _pillow()
        layer = layer.resize((prepared.width, prepared.height), image_module.Resampling.LANCZOS)
    output = io.BytesIO()
    layer.save(output, format="PNG")
    if output.tell() > MAX_MASK_BYTES:
        raise AsxError("Markup 文件超过上传限制。", code="invalid_image_markup")
    data = output.getvalue()
    return PreparedImage(uploads.stage(data), "image/png", len(data), layer.width, layer.height, False)
