"""Offline contract tests for the six-league feed."""

import contextlib
from copy import deepcopy
import datetime as dt
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import update_schedule as feed


TODAY = dt.date(2026, 12, 23)
NOW = dt.datetime(2026, 12, 23, 12, tzinfo=dt.timezone.utc)
CLUBS = {1 + 2 * i + side: i for i in range(6) for side in range(2)}


def event(league=0, day=TODAY, hour=13):
    event_id = str(700 + league)
    when = f"{day}T{hour:02}:00Z"
    status = {"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}}
    pair = [{"id": str(1 + 2 * league + i), "homeAway": role,
             "team": {"id": str(1 + 2 * league + i)}} for i, role in enumerate(("home", "away"))]
    return {"id": event_id, "date": when, "status": status,
            "competitions": [{"id": event_id, "date": when, "status": deepcopy(status),
                              "timeValid": True, "competitors": pair[::-1],
                              "venue": {"fullName": "Städtisches Stadion"}}]}


def board(slug, day):
    index = feed.LEAGUES.index(slug)
    dates = [f"{TODAY + dt.timedelta(days=n)}T07:00Z" for n in (-1, 1, 28)]
    games = [event(index, day, 13 + index)] if day != TODAY else []
    return {"leagues": [{"slug": slug, "calendarType": "day", "calendar": dates}], "events": games}


def parse(row):
    return feed.game(row, TODAY, 0, CLUBS, NOW, set())


class LeagueFeedTests(unittest.TestCase):
    def setUp(self):
        stream = contextlib.redirect_stdout(io.StringIO())
        stream.__enter__()
        self.addCleanup(stream.__exit__, None, None, None)

    def test_calendar_limits_and_ties(self):
        def provider(slug, day):
            self.assertIn(day, (TODAY, TODAY + dt.timedelta(days=1)))
            data = board(slug, day)
            if day != TODAY:
                kickoff = f"{day}T17:00Z"
                row = data["events"][0]
                row["date"] = row["competitions"][0]["date"] = kickoff
                row["id"] = row["competitions"][0]["id"] = str(800 - int(row["id"]))
                data["events"].append(deepcopy(row))
            return data
        result = feed.collect(NOW, CLUBS, provider)
        self.assertEqual([r[0] for r in result["games"]], list(range(95, 101)))
        self.assertEqual(result["at"], int(NOW.timestamp()))
        self.assertEqual(result["v"], 1)
        self.assertEqual(json.loads(feed.encode(result)), result)

    def test_role_order_and_ascii_venue(self):
        item = event()
        self.assertEqual(parse(item), [700, int(NOW.timestamp()) + 3600, 0, 1, 2, "Stadtisches Stadion"])
        item["competitions"][0]["venue"]["fullName"] = "Börussia " * 12
        self.assertLessEqual(len(parse(item)[-1].encode("ascii")), 48)

    def test_nonfuture_and_unconfirmed_skipped(self):
        for hour in (11, 12):
            self.assertIsNone(parse(event(hour=hour)))
        for status in ("STATUS_CANCELED", "STATUS_FULL_TIME", "STATUS_POSTPONED", "STATUS_IN_PROGRESS"):
            row = event()
            row["status"]["type"]["name"] = status
            self.assertIsNone(parse(row))
        for value in (False, "true", 1, None):
            row = event()
            row["competitions"][0]["timeValid"] = value
            self.assertIsNone(parse(row))
        row = event()
        row["competitions"][0]["status"]["type"]["detail"] = "TBD"
        self.assertIsNone(parse(row))

    def test_unknown_club_never_mapped_to_a_different_team(self):
        row = event()
        competitor = row["competitions"][0]["competitors"][0]
        competitor["id"] = competitor["team"]["id"] = "5000"
        unknown = set()
        self.assertIsNone(feed.game(row, TODAY, 0, CLUBS, NOW, unknown))
        self.assertEqual(unknown, {5000})

    def test_identity_and_date_disagreements_abort(self):
        for kind in ("home", "id", "game", "day", "hour", "status", "league"):
            row = event()
            comp = row["competitions"][0]
            if kind == "home":
                comp["competitors"][0]["homeAway"] = "home"
            if kind == "id":
                comp["competitors"][0]["team"]["id"] = "999"
            if kind == "game":
                comp["id"] = "701"
            if kind == "day":
                row["date"] = comp["date"] = "2026-12-24T13:00Z"
            if kind == "hour":
                comp["date"] = "2026-12-23T14:00Z"
            if kind == "status":
                comp["status"]["type"]["completed"] = True
            if kind == "league":
                row = event(1)
            with self.subTest(kind=kind), self.assertRaises(ValueError):
                parse(row)

    def test_malformed_and_partial_snapshots_leave_file_alone(self):
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "schedule.json"
            prior = feed.collect(NOW, CLUBS, board)
            feed.publish(prior, target.parent)
            old = target.read_bytes()
            for kind in ("identity", "outage", "partial", "conflict", "overlap", "empty"):
                def faulty(slug, day):
                    data = board(slug, day)
                    if kind == "empty":
                        data["leagues"][0]["calendar"] = [f"{TODAY - dt.timedelta(days=1)}T07:00Z"]
                    if slug == "fra.1" and day != TODAY:
                        if kind == "identity":
                            data["leagues"][0]["slug"] = "eng.1"
                        if kind == "outage":
                            raise OSError("offline")
                        if kind == "partial":
                            data["events"] = []
                        if kind == "overlap":
                            duplicate = deepcopy(data["events"][0])
                            duplicate["id"] = duplicate["competitions"][0]["id"] = "456789"
                            data["events"].append(duplicate)
                        if kind == "conflict":
                            data["events"].append(event(5, day, 19))
                    return data
                with self.subTest(kind=kind), self.assertRaises((OSError, ValueError)):
                    feed.publish(feed.collect(NOW, CLUBS, faulty), target.parent)
                self.assertEqual(target.read_bytes(), old)
            with patch.object(feed.os, "replace", side_effect=OSError("storage full")):
                with self.assertRaises(OSError):
                    feed.publish(dict(prior, at=prior["at"] + 86400), target.parent)
            self.assertEqual(target.read_bytes(), old)
            self.assertEqual(list(target.parent.iterdir()), [target])

    def test_publication_freshness_and_byte_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            data = feed.collect(NOW, CLUBS, board)
            self.assertTrue(feed.publish(data, dest))
            self.assertFalse(feed.publish(dict(data, at=data["at"] + 21600), dest))
            with self.assertRaises(ValueError):
                feed.publish(dict(data, at=data["at"] - 60), dest)
            self.assertTrue(feed.publish(dict(data, at=data["at"] + 86400), dest))
            with self.assertRaises(ValueError):
                feed.publish(dict(data, payload="x" * feed.MAX_BYTES), dest)

    def test_official_catalog_unique(self):
        clubs = feed.catalog(Path(__file__).resolve().parents[1] / "club_catalog" / "clubs.json")
        self.assertEqual(clubs[929], 0)
        self.assertEqual(clubs[817], 0)
        self.assertEqual(set(clubs.values()), set(range(6)))


if __name__ == "__main__":
    unittest.main()
