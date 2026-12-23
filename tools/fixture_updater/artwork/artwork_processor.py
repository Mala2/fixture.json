"""Deterministic conversion of provider images into bounded badge PNGs."""

from __future__ import annotations

import hashlib
import io
import warnings
from dataclasses import dataclass

from PIL import Image, ImageOps, UnidentifiedImageError

from . import ArtworkError

BADGE_WIDTH = 96
BADGE_HEIGHT = 96
MAXIMUM_SOURCE_PIXELS = 16_000_000
MAXIMUM_OUTPUT_BYTES = 64 * 1024


@dataclass(frozen=True)
class ProcessedArtwork:
    data: bytes
    sha256: str
    width: int
    height: int
    format: str


def _open_verified_image(source: bytes) -> Image.Image:
    if not isinstance(source, bytes) or not source:
        raise ArtworkError("artwork source image is empty")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(source)) as probe:
                width, height = probe.size
                if (
                    width < 1
                    or height < 1
                    or width * height > MAXIMUM_SOURCE_PIXELS
                ):
                    raise ArtworkError(
                        "artwork source pixel count exceeds limit"
                    )
                probe.verify()

            image = Image.open(io.BytesIO(source))
            if image.size[0] * image.size[1] > MAXIMUM_SOURCE_PIXELS:
                image.close()
                raise ArtworkError(
                    "artwork source pixel count exceeds limit"
                )
            image.load()
            return image
    except ArtworkError:
        raise
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        UnidentifiedImageError,
        OSError,
        SyntaxError,
        ValueError,
    ) as error:
        raise ArtworkError("artwork source image is malformed") from error


def process_team_badge(source: bytes) -> ProcessedArtwork:
    image = _open_verified_image(source)
    try:
        oriented = ImageOps.exif_transpose(image)
        rgba = oriented.convert("RGBA")
        scale = min(
            BADGE_WIDTH / rgba.width,
            BADGE_HEIGHT / rgba.height,
        )
        resized_size = (
            max(1, min(BADGE_WIDTH, round(rgba.width * scale))),
            max(1, min(BADGE_HEIGHT, round(rgba.height * scale))),
        )
        rgba = rgba.resize(
            resized_size,
            resample=Image.Resampling.LANCZOS,
            reducing_gap=3.0,
        )
        canvas = Image.new(
            "RGBA",
            (BADGE_WIDTH, BADGE_HEIGHT),
            (0, 0, 0, 0),
        )
        offset = (
            (BADGE_WIDTH - rgba.width) // 2,
            (BADGE_HEIGHT - rgba.height) // 2,
        )
        canvas.alpha_composite(rgba, dest=offset)

        output = io.BytesIO()
        canvas.save(
            output,
            format="PNG",
            optimize=True,
            compress_level=9,
        )
        encoded = output.getvalue()
    except (OSError, SyntaxError, ValueError) as error:
        raise ArtworkError("artwork image processing failed") from error
    finally:
        image.close()

    if len(encoded) > MAXIMUM_OUTPUT_BYTES:
        raise ArtworkError("processed artwork exceeds 64 KB limit")
    validate_processed_png(encoded, BADGE_WIDTH, BADGE_HEIGHT)
    digest = hashlib.sha256(encoded).hexdigest()
    return ProcessedArtwork(
        data=encoded,
        sha256=digest,
        width=BADGE_WIDTH,
        height=BADGE_HEIGHT,
        format="png",
    )


def validate_processed_png(
    encoded: bytes,
    expected_width: int,
    expected_height: int,
) -> None:
    if not encoded or len(encoded) > MAXIMUM_OUTPUT_BYTES:
        raise ArtworkError("processed PNG size is invalid")
    try:
        with Image.open(io.BytesIO(encoded)) as image:
            if image.format != "PNG":
                raise ArtworkError("processed artwork is not PNG")
            if image.size != (expected_width, expected_height):
                raise ArtworkError("processed PNG dimensions are invalid")
            if image.mode != "RGBA":
                raise ArtworkError("processed PNG does not preserve alpha")
            image.load()
    except ArtworkError:
        raise
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError) as error:
        raise ArtworkError("processed PNG is malformed") from error
