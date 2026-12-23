#!/usr/bin/env python3
"""Publish 90 days of confirmed league and cup kickoffs for SPORTVISION v2."""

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
from urllib.request import Request, build_opener

import update_schedule as base
from update_schedule import UTC, check

COMPETITIONS = base.LEAGUES + ("uefa.champions", "afc.champions", "ksa.kings.cup")
HORIZON = 90
MAX_GAMES = 1200
MAX_GUESTS = 128
MAX_BYTES = 112 * 1024
MAX_RESPONSE = 4 * 1024 * 1024
MONTH_LIMIT = 300


def fetch(slug, month):
    """ESPN accepts a calendar month, even when an arbitrary date range fails."""
    check(slug in COMPETITIONS and type(month) is dt.date and month.day == 1, "invalid monthly request")
    url = (f"https://site.api.espn.com/apis/site/v2/sports/soccer/{slug}/scoreboard"
           f"?dates={month:%Y%m}&limit={MONTH_LIMIT}")
    req = Request(url, headers={"Accept-Encoding": "gzip", "User-Agent": "SPORTVISION-schedule/2.0"})
    for attempt in range(3):
        time.sleep(0.3 if not attempt else 3 * attempt)
        try:
            with build_opener(base.NoRedirect).open(req, timeout=20) as response:
                check(response.status == 200 and response.headers.get_content_type() == "application/json",
                      f"{slug} expected JSON scoreboard")
                raw = response.read(MAX_RESPONSE + 1)
                check(0 < len(raw) <= MAX_RESPONSE, "response size")
                if raw.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                        raw = stream.read(MAX_RESPONSE + 1)
                    check(0 < len(raw) <= MAX_RESPONSE, "decompressed response size")
                return json.loads(raw.decode("utf-8"))
        except (OSError, EOFError, json.JSONDecodeError) as exc:
            if attempt == 2:
                raise RuntimeError(f"{slug} {month:%Y-%m}: scoreboard unavailable") from exc


def months(start, stop):
    month = start.date().replace(day=1)
    while dt.datetime.combine(month, dt.time.min, UTC) < stop:
        yield month
        month = (month + dt.timedelta(days=31)).replace(day=1)


def scoreboard(data, slug, month):
    """Guard against a wrong month, a truncated result, or a missing league matchday."""
    check(isinstance(data, dict) and isinstance(data.get("leagues"), list) and len(data["leagues"]) == 1,
          f"{slug} missing competition")
    header = data["leagues"][0]
    kind = "day" if slug in base.LEAGUES else "list"
    check(isinstance(header, dict) and header.get("slug") == slug and header.get("calendarType") == kind,
          f"{slug} invalid competition")
    calendar = header.get("calendar")
    check(isinstance(calendar, list) and len(calendar) <= 750, f"{slug} invalid calendar")
    events = data.get("events")
    check(isinstance(events, list) and len(events) < MONTH_LIMIT, f"{slug} missing or truncated events")
    dates = set()
    for event in events:
        check(isinstance(event, dict), f"{slug} malformed event")
        day = base.instant(event.get("date")).date()
        check(day.replace(day=1) == month, f"{slug} wrong scoreboard month")
        dates.add(day)
    if kind == "day":
        advertised = {base.instant(value).date() for value in calendar}
        check(all(day in dates for day in advertised if day.replace(day=1) == month),
              f"{slug} {month:%Y-%m} missing matchday")
    return events


def guest_label(team):
    name = base.venue_name({"fullName": team.get("displayName") or team.get("shortDisplayName")})
    name = name[:32].rstrip()
    check(re.search(r"[A-Za-z0-9]", name), "missing guest name")
    code = team.get("abbreviation") or ""
    check(isinstance(code, str), "invalid guest code")
    code = re.sub(r"[^A-Z0-9]", "", code.upper())[:5]
    if len(code) < 2:
        code = re.sub(r"[^A-Z0-9]", "", name.upper())[:3]
    check(2 <= len(code) <= 5, "missing guest code")
    return [name, code]


def cup_game(event, day, index, clubs, now, guests):
    """Validate the same event/participant identities as v1, then apply cup eligibility."""
    if not base.scheduled(event):
        return None
    parts = event.get("competitions")
    check(isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict), "invalid cup event")
    part = parts[0]
    if not base.scheduled(part) or part.get("timeValid") is not True:
        return None
    sides = part.get("competitors")
    check(isinstance(sides, list) and len(sides) == 2, "invalid cup participants")
    teams = {}
    for side in sides:
        check(isinstance(side, dict) and isinstance(side.get("team"), dict), "missing cup team")
        team = side["team"]
        if re.match(r"^(?:TBD|TBA|Winner|Loser|To be (?:decided|determined))\b",
                    str(team.get("displayName", "")).strip(), re.I):
            return None
        teams[base.integer_id(team.get("id"))] = team
    row = base.game(event, day, index, dict.fromkeys(teams, index), now, set())
    known = teams.keys() & clubs.keys()
    if not row or not known:
        return None
    check(all((clubs[tid] != 0) == (index == 6) for tid in known), "ineligible club for cup")
    for tid in teams.keys() - known:
        label = guest_label(teams[tid])
        check(guests.setdefault(tid, label) == label, "conflicting guest details")
        check(len(guests) <= MAX_GUESTS, "guest count limit")
    return row


def collect(now, clubs, request=fetch, days=HORIZON):
    check(now.tzinfo is not None, "clock needs a timezone")
    check(type(days) is int and 1 <= days <= HORIZON, "invalid day count")
    now = now.astimezone(UTC).replace(microsecond=0)
    stop = now + dt.timedelta(days=days)
    games, guests, occupied, unknown = {}, {}, set(), set()
    for index, slug in enumerate(COMPETITIONS):
        before = len(games)
        for month in months(now, stop):
            events = scoreboard(request(slug, month), slug, month)
            for event in events:
                when = base.instant(event["date"])
                if not now < when < stop:
                    continue
                if index < len(base.LEAGUES):
                    row = base.game(event, when.date(), index, clubs, now, unknown)
                else:
                    row = cup_game(event, when.date(), index, clubs, now, guests)
                if row is None:
                    continue
                if row[0] in games:
                    check(games[row[0]] == row, "conflicting duplicate event")
                    continue
                slots = {(row[1], team) for team in row[3:5]}
                check(occupied.isdisjoint(slots), "a club has two events at the same time")
                occupied.update(slots)
                games[row[0]] = row
                check(len(games) <= MAX_GAMES, "game count limit")
        print(f"{slug}: {len(games) - before} scheduled", flush=True)
    if unknown:
        print("Skipped league games with uncatalogued IDs:", *sorted(unknown), file=sys.stderr)
    check(games, "no confirmed games, keeping the last complete calendar")
    return {"v": 2, "at": int(now.timestamp()),
            "games": sorted(games.values(), key=lambda row: (row[1], row[0])),
            "guests": [[tid, *guests[tid]] for tid in sorted(guests)]}


def encode(matches):
    payload = (json.dumps(matches, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    check(len(payload) <= MAX_BYTES, "matches byte limit")
    return payload


def publish(matches, directory):
    payload = encode(matches)
    directory.mkdir(exist_ok=True, parents=True)
    target = directory / "matches.json"
    if target.is_file():
        try:
            prior = json.loads(target.read_bytes())
        except ValueError:
            prior = None
        if isinstance(prior, dict) and prior.get("v") == 2 and type(prior.get("at")) is int:
            check(prior["at"] <= matches["at"], "a newer calendar already exists")
            if (prior.get("games") == matches["games"] and prior.get("guests") == matches["guests"]
                    and matches["at"] - prior["at"] < 86400):
                return False
    handle, name = tempfile.mkstemp(prefix=".matches-", dir=directory)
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
    parser.add_argument("--days", type=int, default=HORIZON, help="rolling window in days, 1 to 90")
    args = parser.parse_args()
    matches = collect(dt.datetime.now(UTC), base.catalog(args.catalog), days=args.days)
    changed = publish(matches, args.output_dir)
    print(f"{len(matches['games'])} games, {len(matches['guests'])} guests. File {'updated' if changed else 'unchanged'}.")


if __name__ == "__main__":
    main()
