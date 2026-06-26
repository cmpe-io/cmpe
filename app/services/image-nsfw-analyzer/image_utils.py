"""
Image utilities — format detection, conversion, error handling.
Supported formats: JPEG, PNG, WebP, AVIF, HEIC
"""
from __future__ import annotations
import base64, io, imghdr
from typing import Tuple

from PIL import Image
from prometheus_client import Counter

# Register format plugins
try:
    import pillow_avif  # noqa — registers AVIF
except ImportError:
    pass

try:
    from pillow_heif import register_heif_opener
    register_heif_opener()
except ImportError:
    pass

SUPPORTED_FORMATS = {"jpeg", "png", "webp", "avif", "heic", "heif"}

IMAGE_FORMAT_TOTAL = Counter(
    "cmpe_image_format_total",
    "Image requests by format",
    ["format", "analyzer"]
)
IMAGE_ERROR_TOTAL = Counter(
    "cmpe_image_error_total",
    "Image processing errors",
    ["error", "analyzer"]
)


class ImageError(Exception):
    def __init__(self, error_code: str, message: str):
        self.error_code = error_code
        self.message    = message
        super().__init__(message)


def decode_image(image_b64: str, analyzer: str) -> Tuple[Image.Image, str]:
    """
    Decode base64 image, detect format, convert to RGB.
    Returns (PIL Image, format_name).
    Raises ImageError on failure.
    """
    # Clean base64
    if "," in image_b64:
        image_b64 = image_b64.split(",", 1)[1]
    image_b64 = image_b64.strip().replace("\n", "").replace(" ", "")

    try:
        image_bytes = base64.b64decode(image_b64)
    except Exception:
        IMAGE_ERROR_TOTAL.labels(error="invalid_base64", analyzer=analyzer).inc()
        raise ImageError("invalid_base64", "Invalid base64 encoding")

    # Detect format
    fmt = _detect_format(image_bytes)

    if fmt not in SUPPORTED_FORMATS:
        IMAGE_ERROR_TOTAL.labels(error="unsupported_format", analyzer=analyzer).inc()
        raise ImageError(
            "unsupported_format",
            f"Format '{fmt}' is not supported. Supported formats: JPEG, PNG, WebP, AVIF, HEIC"
        )

    IMAGE_FORMAT_TOTAL.labels(format=fmt, analyzer=analyzer).inc()

    # Open and convert to RGB
    try:
        img = Image.open(io.BytesIO(image_bytes)).convert("RGB")
        return img, fmt
    except Exception as e:
        IMAGE_ERROR_TOTAL.labels(error="open_failed", analyzer=analyzer).inc()
        raise ImageError("open_failed", f"Could not open image: {e}")


def _detect_format(image_bytes: bytes) -> str:
    """Detect image format from bytes."""
    # Check magic bytes
    if image_bytes[:4] == b'\x00\x00\x00\x1c' or b'ftyp' in image_bytes[4:12]:
        if b'avif' in image_bytes[8:16]:
            return "avif"
        if b'heic' in image_bytes[8:16] or b'mif1' in image_bytes[8:16]:
            return "heic"
    if image_bytes[:4] == b'RIFF' and image_bytes[8:12] == b'WEBP':
        return "webp"

    # Use imghdr for standard formats
    fmt = imghdr.what(None, h=image_bytes)
    if fmt:
        return fmt

    # Try Pillow as fallback
    try:
        img = Image.open(io.BytesIO(image_bytes))
        return (img.format or "unknown").lower()
    except Exception:
        return "unknown"
