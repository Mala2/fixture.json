#!/usr/bin/env python3
"""Publish a compact, UTC-only, league fixture calendar. Standard library only."""

import argparse
import datetime as dt
import gzip
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import unicodedata
from urllib.request import HTTPRedirectHandler, Request, build_opener

LEAGUES = ("ksa.1", "eng.1", "esp.1", "ita.1", "ger.1", "fra.1")
HORIZON = 28
MAX_BYTES = 48 * 1024
MAX_GAMES = 450
MAX_RESPONSE = 2 * 1024 * 1024
UTC = dt.timezone.utc


def check(ok, message):
    if not ok:
        raise ValueError(message)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise ValueError("unexpected scoreboard redirect")


def fetch(slug, day):
    """Use a calendar day per request. ESPN's soccer feed has no reliable range endpoint."""
    check(slug in LEAGUES and type(day) is dt.date, "invalid scoreboard request")
    url = f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard?dates={day:%Y%m%d}"
    req = Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "SPORTVISION-schedule/1.0"})
    for attempt in range(3):
        try:
            with build_opener(NoRedirect).open(req, timeout=15) as response:
                check(response.status == 200 and response.headers.get_content_type() == "application/json",
                      "expected JSON scoreboard")
                raw = response.read(MAX_RESPONSE + 1)
                check(0 < len(raw) <= MAX_RESPONSE, "response size")
                if raw.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as f:
                        raw = f.read(MAX_RESPONSE + 1)
                    check(0 < len(raw) <= MAX_RESPONSE, "decompressed response size")
                return json.loads(raw.decode("utf-8"))
        except (OSError, EOFError, json.JSONDecodeError) as exc:
            if attempt == 2:
                raise RuntimeError(f"{slug} {day}: scoreboard unavailable") from exc
            time.sleep(3 * (attempt + 1))


def instant(text):
    check(isinstance(text, str) and re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d(?::\d\d)?Z", text), "UTC date expected")
    return dt.datetime.fromisoformat(text[:-1] + "+00:00")


def league_header(data, slug):
    check(isinstance(data, dict) and isinstance(data.get("leagues"), list) and len(data["leagues"]) == 1,
          f"{slug} missing league")
    league = data["leagues"][0]
    check(isinstance(league, dict) and league.get("slug") == slug and league.get("calendarType") == "day",
          f"{slug} unexpected league identity")
    check(isinstance(data.get("events"), list) and len(data["events"]) <= 64, f"{slug} events limit")
    return league


def calendar(data, slug, start):
    entries = league_header(data, slug).get("calendar")
    check(isinstance(entries, list) and 0 < len(entries) <= 750, f"{slug} invalid calendar")
    stop = start + dt.timedelta(days=HORIZON)
    return sorted({d for d in (instant(value).date() for value in entries) if start <= d < stop})


def integer_id(text):
    check(isinstance(text, str) and re.fullmatch(r"[1-9][0-9]{0,9}", text) and int(text) <= 2147483647,
          "invalid provider ID")
    return int(text)


def catalog(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    check(isinstance(data, dict) and data.get("leagues") == list(LEAGUES), "catalog league order")
    rows = data.get("clubs")
    check(isinstance(rows, list) and 1 <= len(rows) <= 256, "catalog size")
    result = {}
    for club in rows:
        check(isinstance(club, dict), "malformed club")
        team, index = club.get("id"), club.get("league")
        check(type(team) is int and 0 < team <= 2147483647 and team not in result, "catalog club ID")
        check(type(index) is int and 0 <= index < len(LEAGUES), "catalog club league")
        result[team] = index
    check(set(result.values()) == set(range(len(LEAGUES))), "missing league in catalog")
    return result


def venue_name(venue):
    if venue is None:
        return ""
    check(isinstance(venue, dict), "invalid venue")
    name = venue.get("fullName") or ""
    check(isinstance(name, str) and len(name) <= 256, "invalid venue name")
    name = name.translate(str.maketrans({"’": "'", "–": "-", "ß": "ss", "ø": "o", "ł": "l"}))
    text = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    text = " ".join(re.sub(r"[^A-Za-z0-9 .,'&()/-]", " ", text).split())
    return text if len(text) <= 48 else text[:45].rstrip() + "..."


def scheduled(item):
    status = item.get("status")
    check(isinstance(status, dict) and isinstance(status.get("type"), dict), "missing event status")
    kind = status["type"]
    name = kind.get("name")
    check(isinstance(name, str) and name.startswith("STATUS_") and len(name) <= 64, "invalid event status")
    if name != "STATUS_SCHEDULED":
        return False
    check(kind.get("state") == "pre" and kind.get("completed") is False, "inconsistent scheduled status")
    return not any(re.search(r"\b(TBD|TBA|POSTPONED|CANCELED|CANCELLED)\b", str(kind.get(field, "")), re.I)
                   for field in ("description", "detail", "shortDetail"))


def game(event, day, league, clubs, now, unknown):
    check(isinstance(event, dict), "invalid event")
    if not scheduled(event):
        return None
    parts = event.get("competitions")
    check(isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict), "event competitions")
    part = parts[0]
    if not scheduled(part) or part.get("timeValid") is not True:
        return None
    game_id = integer_id(event.get("id"))
    check(game_id == integer_id(part.get("id")), "event and game ID disagree")
    when = instant(event.get("date"))
    check(when.date() == day and instant(part.get("date")) == when and
          instant(part.get("startDate", part["date"])) == when, "inconsistent game date")
    if when <= now:
        return None
    entries = part.get("competitors")
    check(isinstance(entries, list) and len(entries) == 2, "competitor count")
    sides = {}
    for side in entries:
        check(isinstance(side, dict) and isinstance(side.get("team"), dict), "missing team")
        role = side.get("homeAway")
        check(role in ("home", "away") and role not in sides, "invalid home/away assignment")
        team = integer_id(side["team"].get("id"))
        check(team == integer_id(side.get("id")), "competitor ID mismatch")
        sides[role] = team
    home, away = sides["home"], sides["away"]
    check(home != away, "duplicate competitor")
    missing = {team for team in (home, away) if team not in clubs}
    if missing:
        unknown.update(missing)
        return None
    check(clubs[home] == league == clubs[away], "club is in a different league")
    return [game_id, int(when.timestamp()), league, home, away, venue_name(part.get("venue"))]


def collect(now, clubs, request=fetch):
    """Only commit after all requested dates for all leagues are available."""
    check(now.tzinfo is not None, "clock needs a timezone")
    now = now.astimezone(UTC)
    first = now.date()
    games, unknown, occupied = {}, set(), set()
    for league, slug in enumerate(LEAGUES):
        seed = request(slug, first)
        days = calendar(seed, slug, first)
        # The current fixture list can change a few minutes before the calendar.
        if seed["events"] and first not in days:
            days.insert(0, first)
        covered = set()
        n = 0
        for day in days:
            board = seed if day == first else request(slug, day)
            league_header(board, slug)
            check(board["events"], f"{slug} {day}: empty scoreboard on calendar day")
            for event in board["events"]:
                row = game(event, day, league, clubs, now, unknown)
                if row is None:
                    continue
                previous = games.get(row[0])
                check(previous is None or previous == row, "conflicting duplicate event")
                if previous is None:
                    slots = {(row[1], club) for club in row[3:5]}
                    check(occupied.isdisjoint(slots), "a club has two events at the same time")
                    occupied.update(slots)
                    games[row[0]] = row
                    check(len(games) <= MAX_GAMES, "game count limit")
                    covered.update(row[3:5])
                    n += 1
        print(f"{slug}: {n} scheduled, {len(covered)} clubs", flush=True)
    if unknown:
        print("Skipped games with uncatalogued club IDs:", *sorted(unknown), file=sys.stderr)
    check(games, "no confirmed games; keeping the last complete calendar")
    return {"v": 1, "at": int(now.timestamp()), "games": sorted(games.values(), key=lambda row: (row[1], row[0]))}


def encode(schedule):
    payload = (json.dumps(schedule, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    check(len(payload) <= MAX_BYTES, "schedule byte limit")
    return payload


def publish(schedule, directory):
    payload = encode(schedule)
    directory.mkdir(exist_ok=True, parents=True)
    target = directory / "schedule.json"
    if target.is_file():
        try:
            prior = json.loads(target.read_bytes())
        except (ValueError, UnicodeDecodeError):
            prior = None
        if isinstance(prior, dict) and prior.get("v") == 1 and type(prior.get("at")) is int:
            check(prior["at"] <= schedule["at"], "a newer schedule already exists")
            if prior.get("games") == schedule["games"] and schedule["at"] - prior["at"] < 86400:
                return False
    handle, name = tempfile.mkstemp(prefix=".schedule-", dir=directory)
    try:
        with os.fdopen(handle, "wb") as output:
            output.write(payload)
            output.flush()
            os.fsync(output.fileno())
        check(Path(name).read_bytes() == payload, "temporary file did not validate")
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=Path(__file__).resolve().parents[1] / "club_catalog" / "clubs.json")
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    args = parser.parse_args()

    def paced(slug, day):
        time.sleep(0.25)
        return fetch(slug, day)

    schedule = collect(dt.datetime.now(UTC), catalog(args.catalog), paced)
    changed = publish(schedule, args.output_dir)
    print(f"{len(schedule['games'])} scheduled games. File {'updated' if changed else 'unchanged'}.")


if __name__ == "__main__":
    main()
