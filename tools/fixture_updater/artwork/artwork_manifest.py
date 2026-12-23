"""Immutable artwork filenames, raw GitHub URLs, and asset publication."""

from __future__ import annotations

import hashlib
import os
import re
import tempfile
import urllib.parse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from . import ArtworkError
from .artwork_processor import ProcessedArtwork, validate_processed_png

RAW_ASSET_BASE_URL = (
    "https://raw.githubusercontent.com/"
    "Mala2/fixture.json/main/assets/teams"
)
RAW_ASSET_HOST = "raw.githubusercontent.com"
RAW_ASSET_PATH_PREFIX = "/Mala2/fixture.json/main/assets/teams/"
ASSET_FILENAME_PATTERN = re.compile(
    r"^[a-z0-9]+(?:-[a-z0-9]+)*-[0-9a-f]{12}\.png$"
)
SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class PublishedArtwork:
    path: Path
    filename: str
    metadata: dict[str, Any]
    created: bool


def immutable_filename(slug: str, sha256: str) -> str:
    if not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", slug):
        raise ArtworkError("artwork filename slug is invalid")
    if SHA256_PATTERN.fullmatch(sha256) is None:
        raise ArtworkError("artwork SHA-256 is invalid")
    return f"{slug}-{sha256[:12]}.png"


def metadata_for(filename: str, processed: ProcessedArtwork) -> dict[str, Any]:
    url = f"{RAW_ASSET_BASE_URL}/{filename}"
    metadata = {
        "url": url,
        "sha256": processed.sha256,
        "width": processed.width,
        "height": processed.height,
        "format": processed.format,
    }
    validate_artwork_metadata(metadata, "artwork")
    return metadata


def publish_processed_artwork(
    processed: ProcessedArtwork,
    *,
    slug: str,
    asset_directory: Path,
) -> PublishedArtwork:
    filename = immutable_filename(slug, processed.sha256)
    destination = asset_directory / filename
    metadata = metadata_for(filename, processed)

    if destination.exists():
        try:
            existing = destination.read_bytes()
        except OSError as error:
            raise ArtworkError("could not read existing artwork asset") from error
        if existing != processed.data:
            raise ArtworkError(
                "immutable artwork filename collision detected"
            )
        validate_processed_png(existing, processed.width, processed.height)
        return PublishedArtwork(destination, filename, metadata, False)

    asset_directory.mkdir(parents=True, exist_ok=True)
    temporary_path: Path | None = None
    created = True
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            prefix=f".{filename}.",
            suffix=".tmp",
            dir=asset_directory,
            delete=False,
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(processed.data)
            temporary.flush()
            os.fsync(temporary.fileno())
        try:
            os.link(temporary_path, destination)
        except FileExistsError:
            created = False
            try:
                existing = destination.read_bytes()
            except OSError as error:
                raise ArtworkError(
                    "could not read concurrently published artwork asset"
                ) from error
            if existing != processed.data:
                raise ArtworkError(
                    "immutable artwork filename collision detected"
                )
            validate_processed_png(
                existing,
                processed.width,
                processed.height,
            )
        except OSError as error:
            raise ArtworkError(
                "could not atomically publish artwork asset"
            ) from error
    finally:
        if temporary_path is not None:
            try:
                temporary_path.unlink()
            except FileNotFoundError:
                pass
    return PublishedArtwork(destination, filename, metadata, created)


def validate_artwork_metadata(
    value: Any,
    path: str,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ArtworkError(f"{path}: expected object")
    expected_keys = {"url", "sha256", "width", "height", "format"}
    if set(value) != expected_keys:
        raise ArtworkError(f"{path}: artwork keys are invalid")

    url = value["url"]
    sha256 = value["sha256"]
    width = value["width"]
    height = value["height"]
    image_format = value["format"]
    if not isinstance(url, str) or len(url) > 256:
        raise ArtworkError(f"{path}.url: invalid URL")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise ArtworkError(f"{path}.url: URL is malformed") from error
    if (
        parsed.scheme != "https"
        or parsed.netloc != RAW_ASSET_HOST
        or port is not None
        or not parsed.path.startswith(RAW_ASSET_PATH_PREFIX)
        or parsed.query
        or parsed.fragment
        or ".." in parsed.path.split("/")
    ):
        raise ArtworkError(f"{path}.url: URL is not allowed")
    filename = parsed.path.removeprefix(RAW_ASSET_PATH_PREFIX)
    if "/" in filename or ASSET_FILENAME_PATTERN.fullmatch(filename) is None:
        raise ArtworkError(f"{path}.url: asset filename is invalid")
    if not isinstance(sha256, str) or SHA256_PATTERN.fullmatch(sha256) is None:
        raise ArtworkError(f"{path}.sha256: expected lowercase SHA-256")
    if filename.rsplit("-", 1)[-1] != f"{sha256[:12]}.png":
        raise ArtworkError(f"{path}.url: filename hash does not match SHA-256")
    if (
        isinstance(width, bool)
        or not isinstance(width, int)
        or width != 96
    ):
        raise ArtworkError(f"{path}.width: expected 96")
    if (
        isinstance(height, bool)
        or not isinstance(height, int)
        or height != 96
    ):
        raise ArtworkError(f"{path}.height: expected 96")
    if image_format != "png":
        raise ArtworkError(f"{path}.format: expected png")
    return dict(value)


def validate_referenced_asset(
    metadata: Mapping[str, Any],
    *,
    repository_root: Path,
) -> Path:
    validated = validate_artwork_metadata(metadata, "artwork")
    parsed = urllib.parse.urlsplit(validated["url"])
    filename = parsed.path.removeprefix(RAW_ASSET_PATH_PREFIX)
    path = repository_root / "assets" / "teams" / filename
    if not path.is_file():
        raise ArtworkError(f"referenced artwork asset is missing: {filename}")
    try:
        encoded = path.read_bytes()
    except OSError as error:
        raise ArtworkError(f"could not read artwork asset: {filename}") from error
    if hashlib.sha256(encoded).hexdigest() != validated["sha256"]:
        raise ArtworkError(f"artwork asset hash mismatch: {filename}")
    validate_processed_png(encoded, validated["width"], validated["height"])
    return path
