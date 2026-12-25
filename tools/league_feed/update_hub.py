#!/usr/bin/env python3
"""Build SPORTVISION's shared standings, goals and completed match feed."""

import argparse
import collections
import datetime as dt
import gzip
import io
from http.client import IncompleteRead
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from urllib.request import Request, build_opener

import update_matches as matches
import update_schedule as base
from update_schedule import UTC, check

LEAGUES = base.LEAGUES
COMPETITIONS = matches.COMPETITIONS
HISTORY_DAYS = 90
PER_TEAM = 5
LEADER_RANK = 20
MAX_LEADERS = 30
MAX_GAMES = 570
MAX_GUESTS = 160
MAX_BYTES = 112 * 1024
# Deduplicate bursts (manual + scheduled). A verified, unchanged collection
# must be published well before older displays flag it as delayed at 12 h.
UNCHANGED_WINDOW = 30 * 60
FINAL = {"STATUS_FINAL", "STATUS_FULL_TIME", "STATUS_FINAL_AET", "STATUS_FINAL_PEN"}


def fetch(slug, section):
    """Use a fixed HTTPS host. No credentials, user data or response-provided URLs."""
    check(slug in LEAGUES and section in ("tables", "scorers"), "invalid competition request")
    path = (f"v2/sports/soccer/{slug}/standings" if section == "tables" else
            f"site/v2/sports/soccer/{slug}/statistics")
    req = Request("https://site.api.espn.com/apis/" + path,
                  headers={"Accept-Encoding": "gzip", "User-Agent": "SPORTVISION-hub/1.0"})
    for attempt in range(3):
        time.sleep(0.3 if not attempt else 3 * attempt)
        try:
            with build_opener(base.NoRedirect).open(req, timeout=20) as resp:
                check(resp.status == 200 and resp.headers.get_content_type() == "application/json",
                      f"{slug} expected JSON {section}")
                raw = resp.read(matches.MAX_RESPONSE + 1)
                check(0 < len(raw) <= matches.MAX_RESPONSE, "response size")
                if raw.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as stream:
                        raw = stream.read(matches.MAX_RESPONSE + 1)
                    check(0 < len(raw) <= matches.MAX_RESPONSE, "decompressed response size")
                return json.loads(raw.decode("utf-8"))
        except (OSError, EOFError, IncompleteRead, UnicodeDecodeError, json.JSONDecodeError) as exc:
            if attempt == 2:
                raise RuntimeError(f"{slug} {section} unavailable") from exc


def integer(value, low, high):
    # ESPN returns many whole numbers as 14.0, but bool and NaN are invalid.
    check(type(value) in (int, float) and low <= value <= high and value == int(value),
          "expected bounded integer")
    return int(value)


def one(items, name):
    check(isinstance(items, list) and 0 < len(items) <= 128 and
          all(isinstance(row, dict) for row in items), f"missing {name}")
    found = [row for row in items if row.get("name") == name]
    check(len(found) == 1, f"missing or duplicate {name}")
    return found[0]


def table_rows(data, index, clubs, league_id, season):
    slug = LEAGUES[index]
    check(isinstance(data, dict) and data.get("uid") == f"s:600~l:{league_id}",
          f"{slug} unexpected league table")
    children = data.get("children")
    check(isinstance(children, list) and len(children) == 1 and isinstance(children[0], dict),
          f"{slug} unexpected table groups")
    table = children[0].get("standings")
    check(isinstance(table, dict) and table.get("name") == "overall" and table.get("season") == season,
          f"{slug} wrong standings season")
    entries = table.get("entries")
    expected = {club for club, league in clubs.items() if league == index}
    check(isinstance(entries, list) and len(entries) == len(expected) and 1 <= len(entries) <= 30,
          f"{slug} incomplete standings")
    rows = []
    for entry in entries:
        check(isinstance(entry, dict) and isinstance(entry.get("team"), dict), "invalid standings entry")
        cid = base.integer_id(entry["team"].get("id"))
        check(cid in expected, f"{slug} duplicate or uncatalogued team {cid}")
        expected.remove(cid)
        stats = entry.get("stats")
        rank = integer(one(stats, "rank").get("value"), 1, len(entries))
        played = integer(one(stats, "gamesPlayed").get("value"), 0, 99)
        gd = integer(one(stats, "pointDifferential").get("value"), -999, 999)
        # Preserve the provider's official points, including league deductions.
        pts = integer(one(stats, "points").get("value"), -99, 299)
        rows.append([index, rank, cid, played, gd, pts])
    rows.sort()
    check([r[1] for r in rows] == list(range(1, len(rows)+1)), f"{slug} conflicting ranks")
    return rows


def scorer_rows(data, index, clubs, league_id, season, now):
    slug = LEAGUES[index]
    check(isinstance(data, dict) and data.get("status") == "success", f"{slug} missing player stats")
    league = data.get("league")
    check(isinstance(league, dict) and league.get("slug") == slug and
          base.integer_id(league.get("id")) == league_id, f"{slug} unexpected statistics competition")
    check(isinstance(data.get("season"), dict) and data["season"].get("year") == season,
          f"{slug} wrong statistics season")
    stamp = base.instant(data.get("timestamp"))
    check(-300 <= (now-stamp).total_seconds() <= 86400, f"{slug} stale player statistics")
    leaders = one(data.get("stats"), "goalsLeaders").get("leaders")
    check(isinstance(leaders, list) and 1 <= len(leaders) <= 200, f"{slug} missing goal leaders")
    players, seen = [], set()
    for row in leaders:
        check(isinstance(row, dict) and isinstance(row.get("athlete"), dict), "invalid scorer")
        athlete = row["athlete"]
        aid = base.integer_id(athlete.get("id"))
        check(aid not in seen, f"{slug} duplicate scorer")
        seen.add(aid)
        goals = integer(row.get("value"), 0, 999)
        if not goals:
            continue
        if "statistics" in athlete:
            check(integer(one(athlete["statistics"], "totalGoals").get("value"), 0, 999) == goals,
                  "conflicting goal total")
        team = athlete.get("team")
        if not isinstance(team, dict) or not team.get("id"):
            continue   # Unattached players cannot be attributed to a catalog club.
        cid = base.integer_id(team["id"])
        if clubs.get(cid) != index:
            continue   # Current team can be in another league after a transfer.
        name = base.venue_name({"fullName": athlete.get("displayName") or athlete.get("shortName")})
        name = name[:36].strip()
        check(re.search(r"[A-Za-z]", name), "empty player name")
        players.append((goals, cid, name))
    check(players, f"{slug} no attributable goals")
    players.sort(key=lambda p: -p[0])  # Preserve ESPN ordering within a tie.
    rows = []
    for position, (goals, cid, name) in enumerate(players, start=1):
        if position == 1 or goals != rows[-1][-1]:
            rank = position
            if rank > LEADER_RANK:
                break
            # Avoid splitting a tie at the device limit where possible.
            if position > 1 and sum(1 for p in players if p[0] >= goals) > MAX_LEADERS:
                break
        if len(rows) == MAX_LEADERS:
            break
        rows.append([index, rank, cid, name, goals])
    return rows


def score(value):
    if isinstance(value, str):
        check(re.fullmatch(r"0|[1-9][0-9]?", value), "invalid score")
        value = int(value)
    return integer(value, 0, 99)


def result(event, index, clubs):
    """Accept a finished fixture, not a live score, cancellation, or aggregate score."""
    status = event.get("status")
    check(isinstance(status, dict) and isinstance(status.get("type"), dict), "missing event status")
    kind = status["type"]
    if kind.get("state") != "post" or kind.get("completed") is not True or kind.get("name") not in FINAL:
        return None
    eid = base.integer_id(event.get("id"))
    when = base.instant(event.get("date"))
    parts = event.get("competitions")
    check(isinstance(parts, list) and len(parts) == 1 and isinstance(parts[0], dict), "invalid competition")
    part = parts[0]
    check(base.integer_id(part.get("id")) == eid and base.instant(part.get("date")) == when,
          "mismatched final identity")
    other = part.get("status")
    check(isinstance(other, dict) and isinstance(other.get("type"), dict), "missing competition status")
    flag = other["type"]
    check(flag.get("state") == "post" and flag.get("completed") is True and flag.get("name") == kind["name"],
          "conflicting final status")
    sides = part.get("competitors")
    check(isinstance(sides, list) and len(sides) == 2, "invalid final participants")
    teams = {}
    for side in sides:
        check(isinstance(side, dict) and isinstance(side.get("team"), dict), "missing team")
        role = side.get("homeAway")
        cid = base.integer_id(side["team"].get("id"))
        check(role in ("home", "away") and role not in teams and base.integer_id(side.get("id")) == cid,
              "invalid final side")
        teams[role] = (cid, side)
    (home, h), (away, a) = teams["home"], teams["away"]
    check(home != away, "identical teams")
    known = {home, away} & clubs.keys()
    if index < len(LEAGUES):
        check(len(known) == 2 and all(clubs[t] == index for t in known), "league team not in catalog")
    elif not known:
        return None
    else:
        check(all((clubs[t] != 0) == (index == 6) for t in known), "unexpected cup participant")
    hs, az = score(h.get("score")), score(a.get("score"))
    hp = ap = -1
    if kind["name"] == "STATUS_FINAL_PEN" or any(t.get("shootoutScore") is not None for t in (h, a)):
        hp, ap = score(h.get("shootoutScore")), score(a.get("shootoutScore"))
        # A two-leg tie may go to penalties after a non-drawn second leg.
        check(hp != ap, "missing shootout winner")
    guest = {cid: matches.guest_label(side["team"]) for cid, side in teams.values() if cid not in clubs}
    return [eid, int(when.timestamp()), index, home, away, hs, az, hp, ap], guest


def collect(now, clubs, request=fetch, monthly=matches.fetch):
    check(now.tzinfo is not None, "clock needs a timezone")
    now = now.astimezone(UTC).replace(microsecond=0)
    start = now - dt.timedelta(days=HISTORY_DAYS)
    tables, scorers, finals = [], [], {}
    for index, slug in enumerate(COMPETITIONS):
        current = None
        before = len(finals)
        for month in matches.months(start, now + dt.timedelta(seconds=1)):
            try:
                raw = monthly(slug, month)
            except IncompleteRead:
                # The common scoreboard client retries socket/JSON failures
                # internally. Only retry a truncated HTTP transfer here.
                time.sleep(3)
                raw = monthly(slug, month)
            events = matches.scoreboard(raw, slug, month)
            current = raw["leagues"][0]
            for event in events:
                when = base.instant(event.get("date"))
                if not start <= when <= now:
                    continue
                item = result(event, index, clubs)
                if item is None:
                    continue
                eid = item[0][0]
                check(finals.setdefault(eid, item) == item, "conflicting duplicate final")
        if index < len(LEAGUES):
            league_id = base.integer_id(current.get("id"))
            check(isinstance(current.get("season"), dict), "missing scoreboard season")
            season = integer(current["season"].get("year"), now.year-1, now.year)
            tables.extend(table_rows(request(slug, "tables"), index, clubs, league_id, season))
            scorers.extend(scorer_rows(request(slug, "scorers"), index, clubs, league_id, season, now))
        print(f"{slug}: {len(finals)-before} covered finals", flush=True)
    counts = collections.Counter()
    games, guests, slots = [], {}, set()
    for row, opponents in sorted(finals.values(), key=lambda x: (-x[0][1], -x[0][0])):
        selected = [t for t in row[3:5] if t in clubs]
        if all(counts[t] >= PER_TEAM for t in selected):
            continue
        for t in selected:
            check((t, row[1]) not in slots, "two simultaneous games for one club")
            slots.add((t, row[1]))
            counts[t] += 1
        for tid, label in opponents.items():
            check(guests.setdefault(tid, label) == label, "conflicting guest labels")
        games.append(row)
    check(0 < len(games) <= MAX_GAMES and len(guests) <= MAX_GUESTS, "empty or oversized history")
    return {"v": 1, "at": int(now.timestamp()), "tables": tables, "scorers": scorers,
            "games": games, "guests": [[tid, *guests[tid]] for tid in sorted(guests)]}


def encode(hub):
    payload = (json.dumps(hub, ensure_ascii=True, separators=(",", ":"), allow_nan=False) + "\n").encode("ascii")
    check(len(payload) <= MAX_BYTES, "hub too large")
    return payload


def publish(hub, directory):
    payload = encode(hub)
    directory.mkdir(exist_ok=True, parents=True)
    target = directory / "league-hub.json"
    if target.is_file():
        try:
            prior = json.loads(target.read_bytes())
        except ValueError:
            prior = None
        if isinstance(prior, dict) and prior.get("v") == 1 and type(prior.get("at")) is int:
            age = hub["at"] - prior["at"]
            check(age >= 0, "newer hub already exists")
            if (age < UNCHANGED_WINDOW and prior.keys() == hub.keys() and
                    all(prior.get(k) == hub[k] for k in ("tables", "scorers", "games", "guests"))):
                return False
    handle, name = tempfile.mkstemp(prefix=".hub-", dir=directory)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        check(Path(name).read_bytes() == payload, "candidate read-back failed")
        os.replace(name, target)
    finally:
        Path(name).unlink(missing_ok=True)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, default=Path(__file__).resolve().parents[1] / "club_catalog" / "clubs.json")
    parser.add_argument("--output-dir", type=Path, default=Path("."))
    args = parser.parse_args()
    hub = collect(dt.datetime.now(UTC), base.catalog(args.catalog))
    # Never renew an old file on a partial or failed collection.
    changed = publish(hub, args.output_dir)
    print(f"Verified all {len(LEAGUES)} tables and {len(COMPETITIONS)} competitions at {hub['at']} UTC seconds.")
    print(f"{len(hub['tables'])} clubs, {len(hub['scorers'])} scorers, {len(hub['games'])} results. "
          f"Feed {'updated' if changed else 'unchanged'}.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, IncompleteRead) as exc:
        print(f"Hub not published: {exc}", file=sys.stderr)
        sys.exit(1)
