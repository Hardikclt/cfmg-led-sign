from io import BytesIO

import pytest
from PIL import Image, PngImagePlugin

from cfmg_sign.images import SIGN_SIZE, ImageError, process_image, text_image


def image_bytes(size, *, mode="RGB", color="red", kind="PNG", **options):
    buffer = BytesIO()
    Image.new(mode, size, color).save(buffer, kind, **options)
    return buffer.getvalue()


def test_exact_rgb_png_preserves_original_bytes():
    original = image_bytes(SIGN_SIZE, optimize=True)
    assert process_image(original, "crop") == original


@pytest.mark.parametrize("kind", ["JPEG", "WEBP"])
def test_fit_uses_black_bars_and_keeps_center_color(kind):
    converted = Image.open(BytesIO(process_image(image_bytes((60, 60), kind=kind), "fit")))
    assert converted.size == SIGN_SIZE
    assert converted.mode == "RGB"
    assert converted.getpixel((0, 80)) == (0, 0, 0)
    assert converted.getpixel((160, 80))[0] > 240


@pytest.mark.parametrize("mode", ["crop", "stretch"])
def test_fill_or_stretch_has_no_bars(mode):
    converted = Image.open(BytesIO(process_image(image_bytes((60, 60)), mode)))
    assert converted.size == SIGN_SIZE
    assert converted.getpixel((0, 80)) == (255, 0, 0)


def test_rgba_and_extreme_aspect_ratios():
    transparent = image_bytes(SIGN_SIZE, mode="RGBA", color=(255, 0, 0, 0))
    converted = Image.open(BytesIO(process_image(transparent, "fit")))
    assert converted.getpixel((0, 0)) == (0, 0, 0)
    thin = Image.open(BytesIO(process_image(image_bytes((8192, 1)), "fit")))
    assert thin.getpixel((160, 79)) == (255, 0, 0)


def test_normalizes_large_native_png_metadata():
    metadata = PngImagePlugin.PngInfo()
    metadata.add_text("description", "x" * 1_050_000)
    original = image_bytes(SIGN_SIZE, pnginfo=metadata)
    converted = process_image(original, "fit")
    assert len(converted) < 10_000
    assert Image.open(BytesIO(converted)).getpixel((160, 80)) == (255, 0, 0)


@pytest.mark.parametrize("raw", [b"", b"unreadable", b"x" * (8 * 1024 * 1024 + 1)])
def test_rejects_empty_corrupt_or_oversized_inputs(raw):
    with pytest.raises(ImageError):
        process_image(raw, "fit")


def test_rejects_unsupported_format_and_excessive_image_dimensions():
    for invalid in (image_bytes((20, 20), kind="GIF"), image_bytes((8193, 1))):
        with pytest.raises(ImageError):
            process_image(invalid, "fit")


def test_exif_orientation_applies_before_resize():
    orientation = Image.Exif()
    orientation[274] = 6
    raw = image_bytes((80, 160), kind="JPEG", exif=orientation)
    decoded = Image.open(BytesIO(process_image(raw, "fit")))
    assert decoded.getpixel((0, 0))[0] > 240


def test_text_uses_sign_dimensions_and_rejects_oversized_text():
    preview = Image.open(BytesIO(text_image("Open studio\nSaturday at noon")))
    assert preview.size == SIGN_SIZE
    assert preview.getbbox()
    with pytest.raises(ImageError):
        text_image("x" * 241)
