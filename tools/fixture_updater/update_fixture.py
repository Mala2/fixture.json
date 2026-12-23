#!/usr/bin/env python3
"""Fetch and safely publish the next normalized team fixture."""

from __future__ import annotations

import argparse
import json
import logging
import os
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from artwork import ArtworkError
from artwork.artwork_downloader import ArtworkDownloader
from artwork.artwork_manifest import (
    immutable_filename,
    metadata_for,
    publish_processed_artwork,
)
from artwork.artwork_processor import (
    ProcessedArtwork,
    process_team_badge,
)

from normalize_fixture import (
    NormalizationConfig,
    NormalizationError,
    normalize_fixture,
    slugify,
)
from provider_common import (
    NoUpcomingFixture,
    ProviderConfigurationError,
    ProviderError,
)
from provider_thesportsdb import (
    TheSportsDbClient,
    load_provider_sample,
    parse_events_envelope,
    validate_api_key,
    validate_team_id,
)
from validate_output import (
    OutputValidationError,
    replace_if_meaningfully_changed,
    serialize_validated_fixture,
    validate_normalized_fixture,
)

DEFAULT_REFRESH_AFTER_SECONDS = 21_600
DEFAULT_TARGET_TEAM_SLUG = "al-hilal"
DEFAULT_TARGET_TEAM_SHORT_NAME = "HIL"
DEFAULT_TARGET_TEAM_NAME = "Al Hilal"
DEFAULT_OUTPUT_PATH = "fixture.json"
DEFAULT_ALIASES_PATH = Path(__file__).with_name("team_aliases.json")
DEFAULT_PROVIDER = "thesportsdb"

EXIT_CONFIGURATION = 2
EXIT_NO_FIXTURE = 3
EXIT_PROVIDER = 4
EXIT_VALIDATION = 5


@dataclass(frozen=True)
class UpdaterSettings:
    provider: str
    api_key: str
    team_id: str
    output_path: Path
    refresh_after_seconds: int
    target_team_slug: str
    target_team_short_name: str
    target_team_name: str
    aliases_path: Path
    repository_root: Path


def _parse_positive_integer(
    value: str,
    name: str,
    *,
    minimum: int,
    maximum: int,
) -> int:
    text = value.strip()
    if not text.isascii() or not text.isdigit():
        raise ProviderConfigurationError(f"{name} must be an integer")
    parsed = int(text)
    if parsed < minimum or parsed > maximum:
        raise ProviderConfigurationError(
            f"{name} must be between {minimum} and {maximum}"
        )
    return parsed


def settings_from_environment(
    *,
    now_utc: datetime,
    output_override: str | None = None,
) -> UpdaterSettings:
    if now_utc.tzinfo is None or now_utc.utcoffset() is None:
        raise ProviderConfigurationError(
            "now_utc must be a timezone-aware datetime"
        )
    provider = os.environ.get(
        "FIXTURE_PROVIDER",
        DEFAULT_PROVIDER,
    ).strip().lower()
    if provider != DEFAULT_PROVIDER:
        raise ProviderConfigurationError(
            "FIXTURE_PROVIDER must be thesportsdb"
        )
    api_key = validate_api_key(os.environ.get("THESPORTSDB_API_KEY", ""))
    team_id = validate_team_id(
        os.environ.get("THESPORTSDB_TEAM_ID", "")
    )
    refresh_after_seconds = _parse_positive_integer(
        os.environ.get(
            "FIXTURE_REFRESH_AFTER_SECONDS",
            str(DEFAULT_REFRESH_AFTER_SECONDS),
        ),
        "FIXTURE_REFRESH_AFTER_SECONDS",
        minimum=300,
        maximum=86_400,
    )
    target_team_slug = os.environ.get(
        "TARGET_TEAM_SLUG",
        DEFAULT_TARGET_TEAM_SLUG,
    ).strip()
    target_team_short_name = os.environ.get(
        "TARGET_TEAM_SHORT_NAME",
        DEFAULT_TARGET_TEAM_SHORT_NAME,
    ).strip()
    target_team_name = os.environ.get(
        "TARGET_TEAM_NAME",
        DEFAULT_TARGET_TEAM_NAME,
    ).strip()
    if not target_team_slug:
        raise ProviderConfigurationError("TARGET_TEAM_SLUG must not be empty")
    if not target_team_short_name:
        raise ProviderConfigurationError(
            "TARGET_TEAM_SHORT_NAME must not be empty"
        )
    if not target_team_name:
        raise ProviderConfigurationError(
            "TARGET_TEAM_NAME must not be empty"
        )
    output_path = Path(
        output_override
        or os.environ.get("FIXTURE_OUTPUT_PATH", DEFAULT_OUTPUT_PATH)
    )
    aliases_path = Path(
        os.environ.get("TEAM_ALIASES_PATH", str(DEFAULT_ALIASES_PATH))
    )
    repository_root = Path(
        os.environ.get(
            "FIXTURE_REPOSITORY_ROOT",
            str(Path(__file__).resolve().parents[2]),
        )
    ).resolve()
    return UpdaterSettings(
        provider=provider,
        api_key=api_key,
        team_id=team_id,
        output_path=output_path,
        refresh_after_seconds=refresh_after_seconds,
        target_team_slug=target_team_slug,
        target_team_short_name=target_team_short_name,
        target_team_name=target_team_name,
        aliases_path=aliases_path,
        repository_root=repository_root,
    )


def load_aliases(path: str | Path) -> dict[str, str]:
    try:
        with Path(path).open("r", encoding="utf-8") as aliases_file:
            aliases = json.load(aliases_file)
    except (OSError, UnicodeError, json.JSONDecodeError) as error:
        raise ProviderConfigurationError(
            f"could not read team aliases: {error}"
        ) from error
    if not isinstance(aliases, dict):
        raise ProviderConfigurationError(
            "team_aliases.json must contain an object"
        )
    for name, abbreviation in aliases.items():
        if not isinstance(name, str) or not name.strip():
            raise ProviderConfigurationError(
                "team alias names must be non-empty strings"
            )
        if not isinstance(abbreviation, str):
            raise ProviderConfigurationError(
                "team alias values must be strings"
            )
    return aliases


def normalize_provider_payload(
    payload: Any,
    settings: UpdaterSettings,
    aliases: Mapping[str, str],
    *,
    now: datetime,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    fixed_now_utc = now.astimezone(timezone.utc)
    provider_fixture = parse_events_envelope(
        payload,
        settings.team_id,
        now_utc=fixed_now_utc,
        logger=logger,
    )
    normalized = normalize_fixture(
        provider_fixture,
        NormalizationConfig(
            target_team_id=settings.team_id,
            target_team_slug=settings.target_team_slug,
            target_team_short_name=settings.target_team_short_name,
            refresh_after_seconds=settings.refresh_after_seconds,
            target_team_name=settings.target_team_name,
        ),
        aliases,
        now=now,
    )
    return validate_normalized_fixture(normalized)


def _print_sanitized_summary(normalized: Mapping[str, Any]) -> None:
    fixture = normalized["fixture"]
    print(
        "Normalized fixture: "
        f"{fixture['id']} | "
        f"{fixture['home_team']['name']} vs "
        f"{fixture['away_team']['name']} | "
        f"{fixture['kickoff_utc']} | "
        f"{fixture['status']}"
    )


def add_optional_artwork(
    normalized: dict[str, Any],
    provider_fixture: Any,
    provider_client: Any,
    *,
    repository_root: Path,
    publish_assets: bool,
    downloader: ArtworkDownloader | None = None,
    processor: Callable[[bytes], ProcessedArtwork] = process_team_badge,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    artwork_logger = logger or logging.getLogger(__name__)
    source_downloader = downloader or ArtworkDownloader()
    metadata_by_role: dict[str, Any] = {}
    fixture = normalized["fixture"]
    asset_directory = repository_root / "assets" / "teams"

    roles = (
        (
            "home",
            "home_badge",
            provider_fixture.home_team,
            fixture["home_team"],
        ),
        (
            "away",
            "away_badge",
            provider_fixture.away_team,
            fixture["away_team"],
        ),
    )
    for display_role, metadata_key, provider_team, normalized_team in roles:
        provider_id = provider_team.provider_id
        role_label = display_role.capitalize()
        if provider_id is None:
            artwork_logger.warning(
                "%s badge unavailable: provider team ID is missing",
                role_label,
            )
            continue
        try:
            lookup = provider_client.fetch_team_lookup(provider_id)
            artwork_logger.info(
                "%s team lookup result: id=%s | name=%s",
                role_label,
                lookup.provider_id,
                lookup.name,
            )
            if lookup.badge_url is None:
                artwork_logger.warning(
                    "%s badge unavailable: strBadge is missing",
                    role_label,
                )
                continue
            artwork_logger.info(
                "%s badge source: %s",
                role_label,
                lookup.badge_url,
            )
            downloaded = source_downloader.download(lookup.badge_url)
            processed = processor(downloaded.data)
            slug = slugify(normalized_team["name"])
            filename = immutable_filename(slug, processed.sha256)
            if publish_assets:
                published = publish_processed_artwork(
                    processed,
                    slug=slug,
                    asset_directory=asset_directory,
                )
                metadata = published.metadata
                artwork_logger.info(
                    "%s badge asset: %s (%s)",
                    role_label,
                    published.filename,
                    "created" if published.created else "reused",
                )
            else:
                metadata = metadata_for(filename, processed)
                artwork_logger.info(
                    "%s badge asset (dry run): %s",
                    role_label,
                    filename,
                )
            artwork_logger.info(
                "%s badge output: %d x %d | %d bytes",
                role_label,
                processed.width,
                processed.height,
                len(processed.data),
            )
            artwork_logger.info(
                "%s badge SHA-256: %s",
                role_label,
                processed.sha256,
            )
            metadata_by_role[metadata_key] = metadata
        except (ProviderError, ArtworkError, NormalizationError) as error:
            artwork_logger.warning(
                "%s badge unavailable: %s",
                role_label,
                error,
            )

    if metadata_by_role:
        fixture["artwork"] = metadata_by_role
    else:
        fixture.pop("artwork", None)
    return normalized


def build_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Update the ESP32 fixture JSON from TheSportsDB."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="fetch and validate without writing the output file",
    )
    parser.add_argument(
        "--output",
        help="override FIXTURE_OUTPUT_PATH",
    )
    parser.add_argument(
        "--provider-sample",
        help="read a saved provider response instead of using the network",
    )
    return parser


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s: %(message)s")
    logger = logging.getLogger("fixture_updater")
    arguments = build_argument_parser().parse_args()

    try:
        now = datetime.now(timezone.utc)
        settings = settings_from_environment(
            now_utc=now,
            output_override=arguments.output,
        )
        aliases = load_aliases(settings.aliases_path)
        logger.info("Fixture provider: %s", settings.provider)
        logger.info("TheSportsDB team ID: %s", settings.team_id)

        if arguments.provider_sample:
            payload = load_provider_sample(arguments.provider_sample)
            normalized = normalize_provider_payload(
                payload,
                settings,
                aliases,
                now=now,
                logger=logger,
            )
            logger.info(
                "Artwork lookup skipped for saved provider-event sample"
            )
        else:
            provider_client = TheSportsDbClient(
                settings.api_key,
                logger=logger,
            )
            fetch_result = provider_client.fetch_next_event(
                settings.team_id,
                now_utc=now,
            )
            normalized = normalize_fixture(
                fetch_result.fixture,
                NormalizationConfig(
                    target_team_id=settings.team_id,
                    target_team_slug=settings.target_team_slug,
                    target_team_short_name=settings.target_team_short_name,
                    refresh_after_seconds=settings.refresh_after_seconds,
                    target_team_name=settings.target_team_name,
                ),
                aliases,
                now=now,
            )
            add_optional_artwork(
                normalized,
                fetch_result.fixture,
                provider_client,
                repository_root=settings.repository_root,
                publish_assets=not arguments.dry_run,
                logger=logger,
            )
            validate_normalized_fixture(
                normalized,
                repository_root=(
                    settings.repository_root
                    if not arguments.dry_run
                    else None
                ),
            )

        serialize_validated_fixture(
            normalized,
            repository_root=(
                settings.repository_root
                if not arguments.dry_run
                else None
            ),
        )
        logger.info("Normalized schema validation succeeded")
        _print_sanitized_summary(normalized)
        if arguments.dry_run:
            print("Dry run: output file was not modified")
            return 0

        changed = replace_if_meaningfully_changed(
            settings.output_path,
            normalized,
            repository_root=settings.repository_root,
        )
        if changed:
            logger.info("fixture.json updated")
            print(f"Updated normalized fixture: {settings.output_path}")
        else:
            print("No meaningful fixture change; output left untouched")
        return 0
    except NoUpcomingFixture as error:
        logger.warning("%s; existing output preserved", error)
        return EXIT_NO_FIXTURE
    except ProviderConfigurationError as error:
        logger.error("Configuration error: %s", error)
        return EXIT_CONFIGURATION
    except ProviderError as error:
        logger.error("Provider error: %s", error)
        return EXIT_PROVIDER
    except (NormalizationError, OutputValidationError) as error:
        logger.error("Validation error: %s", error)
        return EXIT_VALIDATION


if __name__ == "__main__":
    raise SystemExit(main())
