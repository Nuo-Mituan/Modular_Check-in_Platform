"""Secure SVG icon validation and rasterization.

SVG icons are accepted only as module-local files.  XML parsing uses
defusedxml, active/external content is rejected, and resvg renders the result
to PNG.  SVG markup itself is never returned to the browser.
"""

from __future__ import annotations

import math
import re
from io import BytesIO
from xml.etree.ElementTree import Element, ParseError

import resvg_py
from defusedxml import ElementTree as DefusedElementTree
from defusedxml.common import DefusedXmlException
from PIL import Image, UnidentifiedImageError

from .icon_policy import is_svg

MAX_SVG_BYTES = 64 * 1024
MAX_SVG_PIXELS = 1024 * 1024
MAX_SVG_SIDE = 1024
DEFAULT_SVG_SIZE = (300.0, 150.0)

_FORBIDDEN_TAGS = frozenset(
    {
        "script",
        "foreignobject",
        "iframe",
        "object",
        "embed",
        "audio",
        "video",
        "canvas",
        "handler",
        "listener",
        "link",
        "meta",
    }
)
_FORBIDDEN_CSS = re.compile(
    r"@import|expression\s*\(|javascript\s*:|vbscript\s*:|behavior\s*:|-moz-binding",
    re.I,
)
_CSS_URL = re.compile(r"url\s*\(\s*(['\"]?)(.*?)\1\s*\)", re.I | re.S)
_SAFE_DATA_IMAGE = re.compile(
    r"^data:image/(?:png|jpe?g|gif|webp);base64,", re.I
)
_LENGTH = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([a-zA-Z%]*)\s*$"
)
_UNIT_SCALE = {
    "": 1.0,
    "px": 1.0,
    "pt": 96.0 / 72.0,
    "pc": 16.0,
    "in": 96.0,
    "cm": 96.0 / 2.54,
    "mm": 96.0 / 25.4,
    "em": 16.0,
    "rem": 16.0,
    "ex": 8.0,
}


class SvgIconError(ValueError):
    """The SVG is malformed or contains content we refuse to render."""


class SvgIconTooLarge(SvgIconError):
    """The SVG's target dimensions exceed the icon pixel limits."""


def _local_name(name: str) -> str:
    return name.rsplit("}", 1)[-1].lower()


def _safe_reference(value: str) -> bool:
    value = value.strip()
    return (
        not value
        or value.startswith("#")
        or bool(_SAFE_DATA_IMAGE.match(value))
    )


def _safe_css(value: str) -> bool:
    if _FORBIDDEN_CSS.search(value):
        return False
    return all(
        _safe_reference(match.group(2)) for match in _CSS_URL.finditer(value)
    )


def _validate_element(element: Element) -> None:
    if not isinstance(element.tag, str):
        raise SvgIconError("SVG 图标包含非法节点")
    tag = _local_name(element.tag)
    if tag in _FORBIDDEN_TAGS:
        raise SvgIconError("SVG 图标包含不允许的元素")
    for raw_name, raw_value in element.attrib.items():
        name = _local_name(raw_name)
        value = str(raw_value)
        if name.startswith("on") or name == "base":
            raise SvgIconError("SVG 图标包含不允许的属性")
        if name in {"href", "src"} and not _safe_reference(value):
            raise SvgIconError("SVG 图标包含外部引用")
        if not _safe_css(value):
            raise SvgIconError("SVG 图标包含不允许的样式")
    if tag == "style" and element.text and not _safe_css(element.text):
        raise SvgIconError("SVG 图标包含不允许的样式")


def _parse_svg(data: bytes, *, max_bytes: int = MAX_SVG_BYTES) -> Element:
    if len(data) > max_bytes:
        raise SvgIconError("SVG 图标文件过大")
    if not is_svg(data):
        raise SvgIconError("图标不是有效的 SVG")
    try:
        root = DefusedElementTree.fromstring(
            data, forbid_dtd=True, forbid_entities=True, forbid_external=True
        )
    except (DefusedXmlException, ParseError, UnicodeDecodeError, ValueError) as exc:
        raise SvgIconError("SVG 图标 XML 不合法") from exc
    if _local_name(root.tag) != "svg":
        raise SvgIconError("SVG 图标根节点不合法")
    for element in root.iter():
        _validate_element(element)
    return root


def _parse_length(value: str | None) -> float | None:
    if value is None:
        return None
    match = _LENGTH.match(value)
    if match is None:
        return None
    unit = match.group(2).lower()
    if unit == "%":
        return None
    scale = _UNIT_SCALE.get(unit)
    if scale is None:
        return None
    number = float(match.group(1))
    return number * scale if math.isfinite(number) else None


def _parse_viewbox(value: str | None) -> tuple[float, float] | None:
    if value is None:
        return None
    parts = re.split(r"[\s,]+", value.strip())
    try:
        numbers = [float(part) for part in parts if part]
    except ValueError as exc:
        raise SvgIconError("SVG viewBox 不合法") from exc
    if (
        len(numbers) != 4
        or not all(math.isfinite(number) for number in numbers)
        or numbers[2] <= 0
        or numbers[3] <= 0
    ):
        raise SvgIconError("SVG viewBox 不合法")
    return numbers[2], numbers[3]


def _target_size(root: Element) -> tuple[int, int]:
    viewbox = _parse_viewbox(root.get("viewBox"))
    width = _parse_length(root.get("width"))
    height = _parse_length(root.get("height"))
    if width is None and height is None:
        if viewbox is not None:
            width, height = viewbox
        else:
            width, height = DEFAULT_SVG_SIZE
    elif width is None:
        width = (
            height * viewbox[0] / viewbox[1]
            if viewbox is not None and height is not None
            else DEFAULT_SVG_SIZE[0]
        )
    elif height is None:
        height = (
            width * viewbox[1] / viewbox[0]
            if viewbox is not None
            else DEFAULT_SVG_SIZE[1]
        )
    if width <= 0 or height <= 0 or not math.isfinite(width * height):
        raise SvgIconError("SVG 尺寸不合法")
    if (
        width > MAX_SVG_SIDE
        or height > MAX_SVG_SIDE
        or width * height > MAX_SVG_PIXELS
    ):
        raise SvgIconTooLarge("SVG 图标尺寸超过限制")
    render_width, render_height = max(1, round(width)), max(1, round(height))
    if (
        render_width > MAX_SVG_SIDE
        or render_height > MAX_SVG_SIDE
        or render_width * render_height > MAX_SVG_PIXELS
    ):
        raise SvgIconTooLarge("SVG 图标尺寸超过限制")
    return render_width, render_height


def _normalize_png(data: bytes) -> bytes:
    try:
        with Image.open(BytesIO(data)) as image:
            if image.format != "PNG":
                raise UnidentifiedImageError("SVG renderer did not return PNG")
            if image.width <= 0 or image.height <= 0:
                raise ValueError("invalid dimensions")
            if image.width * image.height > MAX_SVG_PIXELS:
                raise SvgIconTooLarge("SVG 图标尺寸超过限制")
            rgba = image.convert("RGBA")
            output = BytesIO()
            rgba.save(output, format="PNG", optimize=True)
            return output.getvalue()
    except SvgIconError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as exc:
        raise SvgIconError("SVG 图标渲染失败") from exc


def validate_svg_icon(data: bytes, *, max_bytes: int = MAX_SVG_BYTES) -> None:
    """Reject malformed/dangerous SVG documents without rendering them."""
    if len(data) > max_bytes:
        raise SvgIconTooLarge("SVG 图标文件过大")
    _parse_svg(data, max_bytes=max_bytes)


def rasterize_svg_icon(
    data: bytes, *, max_bytes: int = MAX_SVG_BYTES
) -> bytes:
    """Validate an SVG and return an RGBA PNG; never return SVG markup."""
    if len(data) > max_bytes:
        raise SvgIconTooLarge("SVG 图标文件过大")
    root = _parse_svg(data, max_bytes=max_bytes)
    width, height = _target_size(root)
    try:
        rendered = resvg_py.svg_to_bytes(
            svg_string=data.decode("utf-8-sig"),
            width=width,
            height=height,
            skip_system_fonts=True,
        )
    except Exception as exc:
        raise SvgIconError("SVG 图标渲染失败") from exc
    return _normalize_png(rendered)
