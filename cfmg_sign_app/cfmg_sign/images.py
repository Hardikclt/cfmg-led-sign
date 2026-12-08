"""Bounded, deterministic conversion to a single RGB sign image."""

import warnings
from io import BytesIO

from PIL import Image, ImageDraw, ImageFont, ImageOps

SIGN_SIZE = (320, 160)
MAX_FILE_BYTES = 8 * 1024 * 1024
MAX_EDGE = 8192
MAX_PIXELS = 20_000_000
MAX_TEXT_LENGTH = 240
MAX_PNG_BYTES = 1024 * 1024
FORMATS = ("PNG", "JPEG", "WEBP")
RESIZE_MODES = ("fit", "crop", "stretch")


class ImageError(ValueError):
    """An image could not be converted safely."""


def _png(image: Image.Image) -> bytes:
    image.info.clear()
    with BytesIO() as result:
        image.save(result, "PNG")
        return result.getvalue()


def process_image(raw: bytes, mode: str) -> bytes:
    if mode not in RESIZE_MODES:
        raise ImageError("Choose fit, crop, or stretch.")
    if not raw or len(raw) > MAX_FILE_BYTES:
        raise ImageError("Upload a PNG, JPEG, or WebP image up to 8 MiB.")

    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(BytesIO(raw), formats=FORMATS) as probe:
                width, height = probe.size
                if max(width, height) > MAX_EDGE or width * height > MAX_PIXELS:
                    raise ImageError("Image dimensions exceed 8,192 pixels per side or 20 megapixels.")
                if getattr(probe, "is_animated", False):
                    raise ImageError("Upload a still image. Animated images are unsupported.")
                probe.verify()
            with Image.open(BytesIO(raw), formats=FORMATS) as source:
                source.load()
                orientation = source.getexif().get(274, 1)
                if (
                    source.format == "PNG"
                    and source.mode == "RGB"
                    and source.size == SIGN_SIZE
                    and len(raw) <= MAX_PNG_BYTES
                    and orientation == 1
                    and "transparency" not in source.info
                ):
                    return raw
                oriented = ImageOps.exif_transpose(source)
                if "A" in oriented.getbands() or "transparency" in oriented.info:
                    rgba = oriented.convert("RGBA")
                    rgb = Image.new("RGB", rgba.size, "black")
                    rgb.paste(rgba, mask=rgba.getchannel("A"))
                else:
                    rgb = oriented.convert("RGB")
    except ImageError:
        raise
    except (
        OSError, ValueError, SyntaxError, EOFError, TypeError, OverflowError,
        Image.DecompressionBombError, Image.DecompressionBombWarning,
    ) as exc:
        raise ImageError("The attachment could not be read as a complete PNG, JPEG, or WebP image.") from exc

    if rgb.size == SIGN_SIZE:
        return _png(rgb)

    method = Image.Resampling.LANCZOS
    if mode == "crop":
        return _png(ImageOps.fit(rgb, SIGN_SIZE, method=method))
    if mode == "stretch":
        return _png(rgb.resize(SIGN_SIZE, method))
    scale = min(outer / inner for outer, inner in zip(SIGN_SIZE, rgb.size))
    fitted = rgb.resize(tuple(max(1, round(length * scale)) for length in rgb.size), method)
    canvas = Image.new("RGB", SIGN_SIZE, "black")
    canvas.paste(fitted, tuple((outer - inner) // 2 for outer, inner in zip(SIGN_SIZE, fitted.size)))
    return _png(canvas)


def black_image() -> bytes:
    return _png(Image.new("RGB", SIGN_SIZE, "black"))


def _wrapped_text(text: str, draw: ImageDraw.ImageDraw, font: ImageFont.FreeTypeFont) -> str:
    lines = []
    for paragraph in text.splitlines():
        line = ""
        for word in paragraph.split():
            combined = f"{line} {word}".strip()
            if draw.textlength(combined, font=font) <= 300:
                line = combined
                continue
            if line:
                lines.append(line)
                line = ""
            for character in word:
                if draw.textlength(line + character, font=font) > 300:
                    lines.append(line)
                    line = ""
                line += character
        lines.append(line)
    return "\n".join(lines)


def text_image(text: str) -> bytes:
    text = text.strip()
    if not text or len(text) > MAX_TEXT_LENGTH or any(
        ord(character) < 32 and character not in "\n\r\t" for character in text
    ):
        raise ImageError(f"Enter a text announcement of 1 to {MAX_TEXT_LENGTH} characters.")

    canvas = Image.new("RGB", SIGN_SIZE, "black")
    draw = ImageDraw.Draw(canvas)
    for size in range(48, 9, -2):
        font = ImageFont.load_default(size=size)
        wrapped = _wrapped_text(text, draw, font)
        left, top, right, bottom = draw.multiline_textbbox(
            (0, 0), wrapped, font=font, spacing=4, align="center"
        )
        if right - left <= 300 and bottom - top <= 140:
            position = ((320 - right + left) / 2 - left, (160 - bottom + top) / 2 - top)
            draw.multiline_text(position, wrapped, font=font, fill="white", spacing=4, align="center")
            return _png(canvas)
    raise ImageError("This announcement is too long to fit. Shorten it or remove some line breaks.")
