"""Images in a chat request, sized the way OpenAI sizes them.

Nothing sized them. The Playground and /v1 forwarded whatever arrived, and a
vision runtime turns pixels into tokens: a 12 MP phone photo became a block
of vision tokens competing with the model and its KV cache for the same
memory, which on a laptop with unified memory is how llama-server dies and a
deploy is found `failed` the next morning. OpenAI and Anthropic never let a
raw image reach the model; llama.cpp does, so the budget has to be applied
here. It cannot be a runtime flag either: `--image-max-tokens` is set once
per server, and `detail` is chosen per request.

The rules are OpenAI's patch-based ones (images-vision guide), with patches
of 32x32 px:

    low       fit within 512 x 512
    high      longest side <= 2048, and <= 2,500 patches
    auto      same as high (the default when `detail` is absent)
    original  no resizing; refused above 30,000 patches

Two places differ from OpenAI, on purpose:

- `auto` means `high`. OpenAI's newest models treat `auto` as `original`,
  and full resolution by default is exactly the case that takes a laptop
  down. Whoever wants every pixel asks for `original`.
- Images above MAX_PIXELS are refused, where OpenAI would resize. Decoding
  is width x height x channels of memory before any resizing can happen, and
  a 1 MB PNG can declare a size that decodes to gigabytes. The dimensions
  are read from the header, so the refusal costs nothing.

An image that already fits is passed through byte for byte: no re-encoding,
no quality lost, no CPU spent.
"""

from __future__ import annotations

import base64
import binascii
import io
import math
import threading
import warnings

PATCH = 32
LOW_BOX = 512
HIGH_MAX_SIDE = 2048
HIGH_PATCHES = 2500
ORIGINAL_MAX_PATCHES = 30000
DETAILS = ("auto", "low", "high", "original")

# Pillow's own decompression-bomb threshold (Image.MAX_IMAGE_PIXELS), written
# out so the limit does not move when Pillow is upgraded. A 48 MP photo fits.
MAX_PIXELS = 89_478_485

# OpenAI's list. WEBP is in it, and llama.cpp decodes with stb_image, which
# does not read WEBP at all -- so a WEBP that passed through untouched died
# in the runtime. It is always re-encoded here, which turns a format that
# failed into one that works.
FORMATS = ("PNG", "JPEG", "WEBP", "GIF")
ALWAYS_REENCODE = ("WEBP",)

JPEG_QUALITY = 90

# Decoding and resizing are the memory-hungry part. At most this many images
# are processed at once; the rest wait their turn rather than multiply the
# peak. A threading semaphore because the work runs in worker threads.
CONCURRENCY = 2
_slots = threading.BoundedSemaphore(CONCURRENCY)


class ImageError(ValueError):
    """A sentence the caller can act on; `status` is the HTTP status."""

    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


# ---- sizes: pure arithmetic, no Pillow ----

def patches(width: int, height: int) -> int:
    return math.ceil(width / PATCH) * math.ceil(height / PATCH)


def _fit(width: int, height: int, box_w: int, box_h: int) -> tuple[int, int]:
    """Scale down to fit the box, keeping the aspect ratio; never up.

    Integer arithmetic, so the long side lands exactly on the box edge
    instead of 2047 from a float that came out a hair short. The other side
    is rounded down, as OpenAI's guide does.
    """
    if width <= box_w and height <= box_h:
        return width, height
    if width * box_h >= height * box_w:          # width is the binding side
        return box_w, max(1, height * box_w // width)
    return max(1, width * box_h // height), box_h


def _within_patches(width: int, height: int, budget: int) -> tuple[int, int]:
    """The largest size with this aspect ratio that fits the patch budget.

    Binary search on the long side: the patch count only grows with it, so
    the largest one that fits is found exactly, instead of shrinking by some
    factor and leaving resolution on the table.
    """
    if patches(width, height) <= budget:
        return width, height
    long_side, short_side = max(width, height), min(width, height)

    def size_for(long_px: int) -> tuple[int, int]:
        short_px = max(1, short_side * long_px // long_side)
        return (long_px, short_px) if width >= height else (short_px, long_px)

    lo, hi = 1, long_side
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if patches(*size_for(mid)) <= budget:
            lo = mid
        else:
            hi = mid - 1
    return size_for(lo)


def target_size(width: int, height: int, detail: str = "auto",
                index: int = 1) -> tuple[int, int]:
    """The size the model should receive, or ImageError for `original`
    above the patch limit."""
    if detail == "low":
        return _fit(width, height, LOW_BOX, LOW_BOX)
    if detail == "original":
        count = patches(width, height)
        if count > ORIGINAL_MAX_PATCHES:
            raise ImageError(
                f"image {index} at detail=original is {count:,} patches of "
                f"{PATCH}px; the limit is {ORIGINAL_MAX_PATCHES:,} -- use "
                f"detail=high, which resizes it")
        return width, height
    # high and auto
    w, h = _fit(width, height, HIGH_MAX_SIDE, HIGH_MAX_SIDE)
    return _within_patches(w, h, HIGH_PATCHES)


# ---- the request ----

def _image_parts(messages) -> list[dict]:
    """Every OpenAI image part in the request, in order."""
    found = []
    if not isinstance(messages, list):
        return found
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for part in content:
            if isinstance(part, dict) and part.get("type") == "image_url":
                found.append(part)
    return found


def _url_and_detail(part: dict) -> tuple[str | None, str]:
    image = part.get("image_url")
    if isinstance(image, str):                   # some clients send the bare URL
        return image, "auto"
    if isinstance(image, dict):
        url = image.get("url")
        return (url if isinstance(url, str) else None), (image.get("detail") or "auto")
    return None, "auto"


def has_inline_images(messages) -> bool:
    """Cheap check so a text-only chat never pays for any of this."""
    return any((_url_and_detail(p)[0] or "").startswith("data:")
               for p in _image_parts(messages))


def prepare(messages):
    """Validate and size every inline image, in place. Blocking: run it in a
    worker thread.

    URLs that are not `data:` pass through untouched. Fetching them here
    would have the central download any address a caller names, from inside
    the network it runs in.
    """
    index = 0
    for part in _image_parts(messages):
        url, detail = _url_and_detail(part)
        if url is None or not url.startswith("data:"):
            continue
        index += 1
        if detail not in DETAILS:
            raise ImageError(
                f"image {index}: detail must be one of {', '.join(DETAILS)}")
        with _slots:
            new_url = _prepare_one(url, detail, index)
        if new_url is url:
            continue
        if isinstance(part["image_url"], dict):
            part["image_url"]["url"] = new_url
        else:
            part["image_url"] = new_url
    return messages


def _decode_data_url(url: str, index: int) -> bytes:
    header, sep, data = url.partition(",")
    if not sep or ";base64" not in header:
        raise ImageError(f"image {index}: an inline image must be a base64 data URL")
    try:
        return base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        raise ImageError(f"image {index}: the base64 data is not valid") from None


def _prepare_one(url: str, detail: str, index: int) -> str:
    try:
        from PIL import Image, ImageOps, UnidentifiedImageError
    except ImportError:
        raise ImageError("image support needs Pillow, which is missing from this "
                         "install -- run `sursumai update`", status=503) from None

    raw = _decode_data_url(url, index)
    try:
        with warnings.catch_warnings():
            # the pixel limit below is the check; Pillow's warning is noise
            warnings.simplefilter("ignore", Image.DecompressionBombWarning)
            img = Image.open(io.BytesIO(raw))        # header only, nothing decoded
    except Image.DecompressionBombError:
        raise ImageError(_too_many_pixels(index)) from None
    except (UnidentifiedImageError, OSError, ValueError):
        raise ImageError(f"image {index} could not be read as an image") from None

    fmt = img.format
    if fmt not in FORMATS:
        raise ImageError(f"image {index} is {fmt or 'an unknown format'}; "
                         f"send PNG, JPEG, WEBP or a non-animated GIF")
    if fmt == "GIF" and getattr(img, "n_frames", 1) > 1:
        raise ImageError(f"image {index} is an animated GIF; send a single frame")

    width, height = img.size
    if width * height > MAX_PIXELS:
        raise ImageError(_too_many_pixels(index, width, height))

    target = target_size(width, height, detail, index)
    if target == (width, height) and fmt not in ALWAYS_REENCODE:
        return url

    try:
        if fmt == "JPEG" and target != (width, height):
            # decode straight at a reduced scale: a 48 MP JPEG never exists
            # in memory at full size
            img.draft("RGB", target)
        img.load()
        if target != img.size:
            img = img.resize(target, Image.Resampling.LANCZOS)
        # the photo as the person saw it: a re-encoded file loses the EXIF
        # tag that told viewers to rotate it, so apply it to the pixels
        img = ImageOps.exif_transpose(img)
        return _encode(img, fmt)
    except (OSError, ValueError, SyntaxError):
        raise ImageError(f"image {index} could not be read as an image "
                         f"(the file looks damaged)") from None


def _encode(img, source_format: str) -> str:
    out = io.BytesIO()
    if source_format == "JPEG":
        if img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
        img.save(out, format="JPEG", quality=JPEG_QUALITY)
        mime = "image/jpeg"
    else:
        # lossless, and alpha survives
        if img.mode not in ("RGB", "RGBA", "L", "LA"):
            img = img.convert("RGBA")
        img.save(out, format="PNG")
        mime = "image/png"
    return f"data:{mime};base64,{base64.b64encode(out.getvalue()).decode('ascii')}"


def _too_many_pixels(index: int, width: int | None = None,
                     height: int | None = None) -> str:
    size = f" ({width}x{height}, {width * height / 1e6:.0f} megapixels)" if width else ""
    return (f"image {index} is too large to decode{size}; the limit is "
            f"{MAX_PIXELS / 1e6:.0f} megapixels -- resize it before sending")
