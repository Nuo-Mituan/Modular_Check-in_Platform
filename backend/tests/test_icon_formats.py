"""Regression tests for raster module icon formats."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from app.services.module_icon import ModuleIconInvalid, load_icon


@pytest.mark.parametrize(
    ("fmt", "suffix"),
    [("PNG", ".png"), ("JPEG", ".jpg"), ("JPEG", ".jpeg"), ("WEBP", ".webp")],
)
def test_raster_icon_magic_is_normalized_to_png(
    tmp_path: Path, fmt: str, suffix: str
) -> None:
    output = BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format=fmt)
    path = tmp_path / f"icon{suffix}"
    path.write_bytes(output.getvalue())

    data, media_type, _ = load_icon(path)

    assert media_type == "image/png"
    assert data.startswith(b"\x89PNG\r\n\x1a\n")


def test_suffix_must_match_magic(tmp_path: Path) -> None:
    output = BytesIO()
    Image.new("RGB", (2, 2), "red").save(output, format="PNG")
    path = tmp_path / "icon.jpg"
    path.write_bytes(output.getvalue())
    with pytest.raises(ModuleIconInvalid):
        load_icon(path)


def test_unknown_icon_extension_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "icon.gif"
    path.write_bytes(b"GIF89a")
    with pytest.raises(ModuleIconInvalid):
        load_icon(path)


@pytest.mark.parametrize(
    "body",
    [
        b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><foreignObject></foreignObject></svg>',
        b'<svg xmlns="http://www.w3.org/2000/svg"><use href="https://evil.test/x.svg"/></svg>',
    ],
)
def test_svg_xss_patterns_are_rejected(tmp_path: Path, body: bytes) -> None:
    path = tmp_path / "icon.svg"
    path.write_bytes(body)
    with pytest.raises(ModuleIconInvalid):
        load_icon(path)


def test_oversized_dimensions_return_413(tmp_path: Path) -> None:
    from app.services.module_icon import ModuleIconTooLarge

    path = tmp_path / "icon.png"
    Image.new("RGB", (1025, 1025), "red").save(path, format="PNG")
    with pytest.raises(ModuleIconTooLarge):
        load_icon(path)


def test_icon_response_etag_and_nosniff() -> None:
    from starlette.requests import Request
    from app.routers.modules import _icon_response

    request = Request({"type": "http", "headers": []})
    response = _icon_response(request, b"png", "image/png", 123)
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["etag"].startswith('"123-')
    assert response.headers["cache-control"].endswith("must-revalidate")


def test_decompression_bomb_maps_to_413(monkeypatch, tmp_path: Path) -> None:
    import app.services.module_icon as icon_module
    from app.services.module_icon import ModuleIconTooLarge

    path = tmp_path / "icon.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 10)

    def bomb(*args, **kwargs):
        raise icon_module.Image.DecompressionBombError("too large")

    monkeypatch.setattr(icon_module.Image, "open", bomb)
    with pytest.raises(ModuleIconTooLarge):
        load_icon(path)


def test_valid_svg_is_rasterized_to_rgba_png(tmp_path: Path) -> None:
    path = tmp_path / "icon.svg"
    path.write_bytes(
        b'<svg xmlns="http://www.w3.org/2000/svg" width="32" height="32">'
        b'<rect width="32" height="32" fill="#ff0000"/></svg>'
    )
    data, media_type, _ = load_icon(path)
    assert media_type == "image/png"
    assert data.startswith(b"\x89PNG\r\n\x1a\n")
    with Image.open(BytesIO(data)) as image:
        assert image.format == "PNG"
        assert image.mode == "RGBA"
        assert image.size == (32, 32)
        assert image.convert("RGBA").getpixel((0, 0))[:3] == (255, 0, 0)


def test_svg_dtd_and_entities_are_rejected(tmp_path: Path) -> None:
    path = tmp_path / "icon.svg"
    path.write_bytes(
        b'<?xml version="1.0"?>'
        b'<!DOCTYPE svg [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
        b'<svg xmlns="http://www.w3.org/2000/svg">&xxe;</svg>'
    )
    with pytest.raises(ModuleIconInvalid) as exc:
        load_icon(path)
    assert exc.value.status_code == 415


def test_default_icon_errors_expose_stable_codes(tmp_path: Path) -> None:
    from app.services.module_icon import ModuleIconTooLarge

    bad = tmp_path / "icon.png"
    bad.write_bytes(b"not a png")
    with pytest.raises(ModuleIconInvalid) as invalid:
        load_icon(bad)
    assert invalid.value.code == "icon_format_default"

    huge = tmp_path / "huge.png"
    Image.new("RGB", (1025, 1025), "red").save(huge, format="PNG")
    with pytest.raises(ModuleIconTooLarge) as too_large:
        load_icon(huge)
    assert too_large.value.code == "icon_size_default"


def test_svg_pixel_limit_and_format_code(tmp_path: Path) -> None:
    from app.services.module_icon import ModuleIconTooLarge

    path = tmp_path / "icon.svg"
    path.write_bytes(
        b'<svg xmlns="http://www.w3.org/2000/svg" width="1025" height="1025"/>'
    )
    with pytest.raises(ModuleIconTooLarge) as exc:
        load_icon(path)
    assert exc.value.status_code == 413
    assert exc.value.code == "icon_size_default"

    bad = tmp_path / "bad.svg"
    bad.write_bytes(b"<svg xmlns='http://www.w3.org/2000/svg'><script></script>")
    with pytest.raises(ModuleIconInvalid) as invalid:
        load_icon(bad)
    assert invalid.value.status_code == 415
    assert invalid.value.code == "icon_format_default"
