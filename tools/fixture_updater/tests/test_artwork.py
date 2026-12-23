from __future__ import annotations

import hashlib
import io
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from PIL import Image

UPDATER_DIR = Path(__file__).resolve().parents[1]
if str(UPDATER_DIR) not in sys.path:
    sys.path.insert(0, str(UPDATER_DIR))

from artwork import ArtworkError  # noqa: E402
from artwork.artwork_downloader import (  # noqa: E402
    ArtworkDownloader,
    DownloadedArtwork,
)
from artwork.artwork_manifest import (  # noqa: E402
    immutable_filename,
    publish_processed_artwork,
    validate_referenced_asset,
)
from artwork.artwork_processor import (  # noqa: E402
    MAXIMUM_SOURCE_PIXELS,
    process_team_badge,
)
from normalize_fixture import (  # noqa: E402
    NormalizationConfig,
    normalize_fixture,
)
from provider_thesportsdb import (  # noqa: E402
    SportsDbTeamLookup,
    parse_events_envelope,
)
from update_fixture import add_optional_artwork  # noqa: E402

FIXTURES_DIR = Path(__file__).with_name("fixtures")


def png_bytes(
    size: tuple[int, int] = (40, 20),
    color: tuple[int, int, int, int] = (20, 80, 200, 255),
) -> bytes:
    image = Image.new("RGBA", size, color)
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class FakeImageResponse:
    def __init__(
        self,
        body: bytes,
        *,
        content_type: str = "image/png",
        content_length: int | None = None,
    ) -> None:
        self.status = 200
        self._body = io.BytesIO(body)
        self.headers = {"Content-Type": content_type}
        if content_length is not None:
            self.headers["Content-Length"] = str(content_length)

    def __enter__(self) -> "FakeImageResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def getcode(self) -> int:
        return self.status

    def geturl(self) -> str:
        return "https://r2.thesportsdb.com/images/badge.png"

    def read(self, maximum: int) -> bytes:
        return self._body.read(maximum)


class FakeProviderClient:
    def __init__(self, lookups: dict[str, SportsDbTeamLookup]) -> None:
        self.lookups = lookups

    def fetch_team_lookup(self, team_id: str) -> SportsDbTeamLookup:
        return self.lookups[str(team_id)]


class FakeDownloader:
    def __init__(self, image: bytes, failing_suffix: str = "") -> None:
        self.image = image
        self.failing_suffix = failing_suffix

    def download(self, source_url: str) -> DownloadedArtwork:
        if self.failing_suffix and source_url.endswith(self.failing_suffix):
            raise ArtworkError("simulated badge failure")
        return DownloadedArtwork(self.image, "image/png", source_url)


class ArtworkTests(unittest.TestCase):
    def test_valid_team_badges_are_rgba_and_exact_size(self) -> None:
        for role in ("Al Hilal", "Al-Ahli Doha"):
            with self.subTest(role=role):
                processed = process_team_badge(png_bytes())
                with Image.open(io.BytesIO(processed.data)) as image:
                    self.assertEqual(image.size, (96, 96))
                    self.assertEqual(image.mode, "RGBA")
                    self.assertEqual(image.getpixel((0, 0))[3], 0)

    def test_aspect_ratio_is_preserved_and_centered(self) -> None:
        processed = process_team_badge(png_bytes((40, 20)))
        with Image.open(io.BytesIO(processed.data)) as image:
            self.assertEqual(image.getchannel("A").getbbox(), (0, 24, 96, 72))

    def test_processing_is_deterministic_with_correct_hash_and_name(self) -> None:
        source = png_bytes((31, 53), (10, 20, 30, 180))
        first = process_team_badge(source)
        second = process_team_badge(source)
        self.assertEqual(first.data, second.data)
        self.assertEqual(first.sha256, hashlib.sha256(first.data).hexdigest())
        self.assertEqual(
            immutable_filename("al-hilal", first.sha256),
            f"al-hilal-{first.sha256[:12]}.png",
        )
        changed = process_team_badge(
            png_bytes((31, 53), (10, 20, 31, 180))
        )
        self.assertNotEqual(first.sha256, changed.sha256)
        self.assertNotEqual(
            immutable_filename("al-hilal", first.sha256),
            immutable_filename("al-hilal", changed.sha256),
        )

    def test_existing_identical_asset_is_reused(self) -> None:
        processed = process_team_badge(png_bytes())
        with tempfile.TemporaryDirectory() as directory:
            asset_directory = Path(directory) / "assets" / "teams"
            first = publish_processed_artwork(
                processed,
                slug="al-hilal",
                asset_directory=asset_directory,
            )
            second = publish_processed_artwork(
                processed,
                slug="al-hilal",
                asset_directory=asset_directory,
            )
            self.assertTrue(first.created)
            self.assertFalse(second.created)
            self.assertEqual(first.path, second.path)
            self.assertEqual(len(list(asset_directory.iterdir())), 1)
            self.assertEqual(
                validate_referenced_asset(
                    second.metadata,
                    repository_root=Path(directory),
                ),
                second.path,
            )

    def test_oversized_source_image_is_rejected(self) -> None:
        width = 4001
        height = MAXIMUM_SOURCE_PIXELS // width + 1
        image = Image.new("1", (width, height), 0)
        output = io.BytesIO()
        image.save(output, format="PNG")
        source = output.getvalue()
        with self.assertRaisesRegex(ArtworkError, "pixel count"):
            process_team_badge(source)

    def test_invalid_content_type_and_oversized_response_are_rejected(self) -> None:
        source = png_bytes()
        cases = (
            (
                FakeImageResponse(source, content_type="text/html"),
                "Content-Type",
            ),
            (
                FakeImageResponse(source, content_length=101),
                "size limit",
            ),
        )
        for response, expected in cases:
            with self.subTest(expected=expected):
                downloader = ArtworkDownloader(
                    maximum_source_bytes=100,
                    opener=lambda *args, response=response, **kwargs: response,
                )
                with self.assertRaisesRegex(ArtworkError, expected):
                    downloader.download(
                        "https://r2.thesportsdb.com/images/badge.png"
                    )

    def test_malformed_image_is_rejected(self) -> None:
        with self.assertRaisesRegex(ArtworkError, "malformed"):
            process_team_badge(b"not an image")

    def test_one_badge_failure_keeps_successful_badge(self) -> None:
        payload = json.loads(
            (FIXTURES_DIR / "thesportsdb_next_event.json").read_text(
                encoding="utf-8"
            )
        )
        provider = parse_events_envelope(
            payload,
            "136013",
            now_utc=datetime(2026, 7, 31, tzinfo=timezone.utc),
        )
        normalized = normalize_fixture(
            provider,
            NormalizationConfig(
                target_team_id="136013",
                target_team_slug="al-hilal",
                target_team_short_name="HIL",
                refresh_after_seconds=21600,
            ),
            {"Al-Hilal": "HIL", "Al-Ahli Doha": "AHD"},
            now=datetime(2026, 7, 31, tzinfo=timezone.utc),
        )
        client = FakeProviderClient(
            {
                "136013": SportsDbTeamLookup(
                    "136013",
                    "Al-Hilal",
                    "https://r2.thesportsdb.com/home.png",
                ),
                "138049": SportsDbTeamLookup(
                    "138049",
                    "Al-Ahli Doha",
                    "https://r2.thesportsdb.com/away.png",
                ),
            }
        )
        with tempfile.TemporaryDirectory() as directory:
            add_optional_artwork(
                normalized,
                provider,
                client,
                repository_root=Path(directory),
                publish_assets=True,
                downloader=FakeDownloader(png_bytes(), "away.png"),
            )
            artwork = normalized["fixture"]["artwork"]
            self.assertIn("home_badge", artwork)
            self.assertNotIn("away_badge", artwork)
            self.assertEqual(
                len(list((Path(directory) / "assets" / "teams").iterdir())),
                1,
            )


if __name__ == "__main__":
    unittest.main()
