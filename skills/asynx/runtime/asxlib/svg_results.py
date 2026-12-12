"""Validate static SVG delivery without rasterizing the original asset."""
from __future__ import annotations

import base64
import binascii
import math
import re
import xml.etree.ElementTree as ET
from fractions import Fraction
from pathlib import Path
from typing import Any

from .constants import MAX_IMAGE_RESULT_BYTES
from .errors import AsxError

_SVG_ELEMENTS = {
    "svg", "g", "defs", "path", "rect", "circle", "ellipse", "line", "polyline",
    "polygon", "text", "tspan", "textPath", "title", "desc", "linearGradient",
    "radialGradient", "stop", "clipPath", "mask", "pattern", "use", "symbol",
    "style", "marker", "filter", "feGaussianBlur", "feOffset", "feBlend",
    "feColorMatrix", "feComposite", "feFlood", "feMerge", "feMergeNode",
    "feComponentTransfer", "feFuncR", "feFuncG", "feFuncB", "feFuncA", "feDropShadow",
    "feMorphology", "image",
}
_FRAGMENT = re.compile(r"#[A-Za-z_][\w:.-]*")
# Layered SVGs embed raster layers inline and load their typeface from Google
# Fonts; these are the only two forms of outside content accepted.
_EMBEDDED_RASTER = re.compile(r"data:(image/(?:png|jpeg|webp));base64,([A-Za-z0-9+/=\s]*)", re.IGNORECASE)
_RASTER_SIGNATURES = {
    "image/png": lambda raw: raw.startswith(b"\x89PNG\r\n\x1a\n"),
    "image/jpeg": lambda raw: raw.startswith(b"\xff\xd8\xff"),
    "image/webp": lambda raw: len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP",
}
_FONT_IMPORT = re.compile(
    r"\s*@import\s+url\(\s*(['\"]?)https://fonts\.googleapis\.com/css2\?"
    r"[A-Za-z0-9=&:;@,+%._~-]+\1\s*\)\s*(?:;|$)"
)


def _strip_font_imports(css: str) -> str:
    # Only leading statements are removed, where CSS honours @import, so removal
    # never splices surrounding text into a new token.
    while match := _FONT_IMPORT.match(css):
        css = css[match.end():]
    return css


def _validate_embedded_raster(value: str) -> None:
    value = value.strip()
    match = _EMBEDDED_RASTER.fullmatch(value)
    if match is None:
        raise ValueError("SVG images must embed a PNG, JPEG or WebP data URI")
    # Validate all bytes, retaining only the signature and an incomplete quartet.
    header = b""
    carry = ""
    padded = False
    try:
        for offset in range(match.start(2), match.end(2), 65536):
            encoded = carry + re.sub(r"\s+", "", value[offset:min(match.end(2), offset + 65536)])
            if padded and encoded:
                raise ValueError("data after base64 padding")
            end = len(encoded) - len(encoded) % 4
            raw = base64.b64decode(encoded[:end], validate=True)
            header = (header + raw[:12])[:12]
            carry = encoded[end:]
            padded = padded or "=" in encoded[:end]
        if carry:
            raise ValueError("incomplete base64 quartet")
    except binascii.Error as exc:
        raise ValueError("invalid embedded raster") from exc
    if not _RASTER_SIGNATURES[match.group(1).lower()](header):
        raise ValueError("embedded raster does not match its declared type")


def _validate_css(value: str) -> None:
    if any(token in value for token in ("\\", "/*", "*/", "@")) or re.search(
        r"(?:javascript|data|https?|file):|expression\s*\(|-moz-binding|behavior\s*:", value, re.IGNORECASE
    ):
        raise ValueError("active CSS")
    starts = list(re.finditer(r"url\s*\(", value, re.IGNORECASE))
    urls = list(re.finditer(r"url\s*\((.*?)\)", value, re.IGNORECASE | re.DOTALL))
    if len(starts) != len(urls):
        raise ValueError("unclosed CSS URL")
    for match in urls:
        target = match.group(1).strip()
        if target.startswith(("'", '"')):
            if len(target) < 2 or target[-1] != target[0]:
                raise ValueError("unclosed CSS quote")
            target = target[1:-1].strip()
        if not _FRAGMENT.fullmatch(target):
            raise ValueError("external CSS URL")


def _ratio(width: float, height: float) -> str:
    ratio = Fraction(str(width)) / Fraction(str(height))
    return f"{ratio.numerator}:{ratio.denominator}"


def is_svg(data: bytes) -> bool:
    # Inspect the root opening tag, after XML declarations/comments. HTML error
    # responses must remain unrecognized media, even if they contain SVG icons.
    prefix = data[:65536].lstrip(b"\xef\xbb\xbf \t\r\n")
    prefix = re.sub(br"^(?:(?:<\?.*?\?>|<!--.*?-->)\s*)+", b"", prefix, flags=re.DOTALL)
    return re.match(br"<(?:[A-Za-z_][\w.-]*:)?svg(?:\s|/?>)", prefix) is not None


class _StaticSVG(ET.TreeBuilder):
    """Validate each element as it arrives and release large embedded layers immediately."""

    def __init__(self) -> None:
        super().__init__()
        self.elements = 0

    def doctype(self, *args: Any) -> None:
        raise ValueError("XML entities")

    def pi(self, *args: Any) -> None:
        raise ValueError("XML processing instruction")

    def start(self, tag: str, attrs: dict[str, str]) -> ET.Element:
        svg_namespace = "{http://www.w3.org/2000/svg}"
        name = tag.removeprefix(svg_namespace)
        if self.elements == 0 and tag not in {"svg", f"{svg_namespace}svg"}:
            raise ValueError("not SVG")
        self.elements += 1
        if self.elements > 100_000 or name not in _SVG_ELEMENTS:
            raise ValueError("active SVG")
        embedded = False
        for key, value in attrs.items():
            key = key.rsplit("}", 1)[-1].lower()
            if name == "image" and key == "href":
                _validate_embedded_raster(value)
                embedded = True
                continue
            if key.startswith("on") or key in {"base", "src"} or (key == "href" and not _FRAGMENT.fullmatch(value)):
                raise ValueError("external or executable SVG")
            _validate_css(value)
        if name == "image" and not embedded:
            raise ValueError("SVG image without an embedded raster")
        # Only the root's dimensions are needed after validating the attributes.
        return super().start(tag, attrs if self.elements == 1 else {})

    def end(self, tag: str) -> ET.Element:
        element = super().end(tag)
        if tag.removeprefix("{http://www.w3.org/2000/svg}") == "style":
            _validate_css(_strip_font_imports("".join(element.itertext())))
        return element


def svg_details(data: bytes | Path) -> dict[str, Any]:
    try:
        size = data.stat().st_size if isinstance(data, Path) else len(data)
        if size > MAX_IMAGE_RESULT_BYTES:
            raise ValueError("SVG byte limit")
        parser = ET.XMLParser(target=_StaticSVG())
        if isinstance(data, Path):
            with data.open(encoding="utf-8-sig") as source:
                while chunk := source.read(1024 * 1024):
                    parser.feed(chunk)
        else:
            parser.feed(data.decode("utf-8-sig"))
        root = parser.close()
        details: dict[str, Any] = {"format": "svg"}
        for key in ("width", "height"):
            raw = root.get(key, "")
            if re.fullmatch(r"(?:\d+(?:\.\d+)?|\.\d+)(?:px)?", raw):
                number = float(raw.removesuffix("px"))
                if not math.isfinite(number) or number <= 0:
                    raise ValueError("invalid SVG dimension")
                details[key] = int(number) if number.is_integer() else number
        if "width" in details and "height" in details:
            details["aspect_ratio"] = _ratio(details["width"], details["height"])
        if root.get("viewBox"):
            box = [float(value) for value in re.split(r"[\s,]+", root.attrib["viewBox"].strip())]
            if len(box) != 4 or not all(math.isfinite(value) for value in box) or min(box[2:]) <= 0:
                raise ValueError("invalid SVG viewBox")
            # These are user-space coordinates, not measured output pixels.
            details["view_box"] = box
            details["view_box_aspect_ratio"] = _ratio(box[2], box[3])
        return details
    except (ET.ParseError, ValueError) as exc:
        raise AsxError("SVG 结果无效或包含不支持的活动内容，未保存。", code="invalid_svg_result") from exc
