"""Bounded HTTPS source-image downloader for provider artwork."""

from __future__ import annotations

import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from . import ArtworkError

DEFAULT_TIMEOUT_SECONDS = 10.0
MAXIMUM_SOURCE_BYTES = 2 * 1024 * 1024
READ_CHUNK_BYTES = 64 * 1024
ALLOWED_SOURCE_HOSTS = frozenset(
    {
        "r2.thesportsdb.com",
        "www.thesportsdb.com",
    }
)
ALLOWED_SOURCE_CONTENT_TYPES = frozenset(
    {
        "image/png",
        "image/jpeg",
        "image/webp",
    }
)


@dataclass(frozen=True)
class DownloadedArtwork:
    data: bytes
    content_type: str
    final_url: str


def _validated_source_url(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ArtworkError("artwork source URL is missing")
    url = value.strip()
    if len(url) > 512:
        raise ArtworkError("artwork source URL exceeds length limit")
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError as error:
        raise ArtworkError("artwork source URL is malformed") from error
    hostname = (parsed.hostname or "").lower()
    if (
        parsed.scheme != "https"
        or parsed.username is not None
        or parsed.password is not None
        or port is not None
        or hostname not in ALLOWED_SOURCE_HOSTS
        or not parsed.path.startswith("/")
        or ".." in parsed.path.split("/")
        or parsed.fragment
    ):
        raise ArtworkError("artwork source URL is not allowed")
    return url


def _normalized_content_type(value: str | None) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


class ArtworkDownloader:
    def __init__(
        self,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        maximum_source_bytes: int = MAXIMUM_SOURCE_BYTES,
        opener: Callable[..., Any] = urllib.request.urlopen,
    ) -> None:
        if timeout_seconds <= 0:
            raise ValueError("artwork timeout must be positive")
        if maximum_source_bytes < 1:
            raise ValueError("maximum artwork source size must be positive")
        self._timeout_seconds = timeout_seconds
        self._maximum_source_bytes = maximum_source_bytes
        self._opener = opener

    def download(self, source_url: str) -> DownloadedArtwork:
        validated_url = _validated_source_url(source_url)
        request = urllib.request.Request(
            validated_url,
            headers={
                "Accept": "image/png,image/jpeg,image/webp",
                "User-Agent": "soccer-fixture-updater/1",
            },
            method="GET",
        )
        try:
            with self._opener(
                request,
                timeout=self._timeout_seconds,
            ) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                if status != 200:
                    raise ArtworkError(
                        f"artwork source HTTP status {status}"
                    )

                final_url = validated_url
                get_url = getattr(response, "geturl", None)
                if callable(get_url):
                    final_url = _validated_source_url(get_url())

                headers = getattr(response, "headers", {})
                content_type = _normalized_content_type(
                    headers.get("Content-Type")
                )
                if content_type not in ALLOWED_SOURCE_CONTENT_TYPES:
                    raise ArtworkError(
                        "artwork source Content-Type is not supported"
                    )
                content_length = headers.get("Content-Length")
                if content_length is not None:
                    try:
                        declared_length = int(content_length)
                    except (TypeError, ValueError) as error:
                        raise ArtworkError(
                            "artwork source Content-Length is invalid"
                        ) from error
                    if (
                        declared_length < 0
                        or declared_length > self._maximum_source_bytes
                    ):
                        raise ArtworkError(
                            "artwork source exceeds size limit"
                        )

                body = bytearray()
                while True:
                    chunk = response.read(
                        min(
                            READ_CHUNK_BYTES,
                            self._maximum_source_bytes + 1 - len(body),
                        )
                    )
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > self._maximum_source_bytes:
                        raise ArtworkError(
                            "artwork source exceeds size limit"
                        )
                if not body:
                    raise ArtworkError("artwork source response is empty")
                return DownloadedArtwork(
                    data=bytes(body),
                    content_type=content_type,
                    final_url=final_url,
                )
        except urllib.error.HTTPError as error:
            raise ArtworkError(
                f"artwork source HTTP status {error.code}"
            ) from error
        except (urllib.error.URLError, TimeoutError) as error:
            raise ArtworkError("artwork source request failed") from error
