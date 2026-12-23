"""Offline tests for the v2 matches feed. No credentials or network calls."""

import contextlib
from copy import deepcopy
import datetime as dt
import gzip
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import update_matches as feed


NOW = dt.datetime(2026, 12, 23, 12, tzinfo=dt.timezone.utc)
CLUBS = {1 + 2 * index + side: index for index in range(6) for side in range(2)}
DECEMBER = NOW.date().replace(day=1)


def event(eid=700, home=1, away=2, hours=1):
    stamp = (NOW + dt.timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%MZ")
    status = {"type": {"name": "STATUS_SCHEDULED", "state": "pre", "completed": False}}
    sides = [{"homeAway": role, "id": str(team),
              "team": {"id": str(team), "displayName": f"Club {team}", "abbreviation": f"c{team}"}}
             for role, team in (("away", away), ("home", home))]
    part = {"id": str(eid), "date": stamp, "timeValid": True, "status": deepcopy(status),
            "competitors": sides, "venue": {"fullName": "Städtisches Stadion"}}
    return {"id": str(eid), "date": stamp, "status": status, "competitions": [part]}


def provider(rows):
    def request(slug, month):
        index = feed.COMPETITIONS.index(slug)
        events = [e for e in rows.get(index, []) if e["date"].startswith(month.strftime("%Y-%m-"))]
        kind = "day" if index < 6 else "list"
        calendar = sorted(set(e["date"] for e in events)) if kind == "day" else []
        return {"leagues": [{"slug": slug, "calendarType": kind, "calendar": calendar}], "events": events}
    return request


class MatchesTests(unittest.TestCase):
    def setUp(self):
        silence = contextlib.redirect_stdout(io.StringIO())
        silence.__enter__()
        self.addCleanup(silence.__exit__, None, None, None)

    def collect(self, rows, days=90):
        return feed.collect(NOW, CLUBS, provider(rows), days)

    def test_all_competitions_monthly_across_new_year(self):
        rows = {index: [event(700 + index, index * 2 + 1, index * 2 + 2, 2 + index)] for index in range(6)}
        rows.update({6: [event(515, 3, 81, 420)], 7: [event(516, 80, 1, 1200)],
                     8: [event(517, 2, 1, 1800)]})
        calls = MagicMock(side_effect=provider(rows))
        data = feed.collect(NOW, CLUBS, calls)
        self.assertEqual(calls.call_count, 4 * 9)
        self.assertEqual([r[2] for r in data["games"]], list(range(9)))
        self.assertEqual(data["games"][7][3:6], [80, 1, "Stadtisches Stadion"])
        self.assertEqual(data["guests"], [[80, "Club 80", "C80"], [81, "Club 81", "C81"]])
        self.assertEqual(data["at"], int(NOW.timestamp()))
        self.assertEqual(data["v"], 2)
        self.assertEqual(json.loads(feed.encode(data)), data)

    def test_domestic_survives_empty_cup_months_and_foreign_only_games(self):
        data = self.collect({0: [event()], 6: [event(801, 91, 92)]})
        self.assertEqual([r[0] for r in data["games"]], [700])
        self.assertEqual(data["guests"], [])

    def test_excludes_unconfirmed_draws_and_timestamps(self):
        cup = [event(900 + i, 1, 99, i + 2) for i in range(5)]
        cup[0]["competitions"][0]["timeValid"] = False
        cup[1]["status"]["type"]["name"] = "STATUS_POSTPONED"
        cup[2]["competitions"][0]["status"]["type"]["detail"] = "TBD"
        cup[3]["competitions"][0]["competitors"][0]["team"]["displayName"] = "Winner of semifinal"
        cup[4]["status"]["type"]["shortDetail"] = "TBA"
        rows = {0: [event(hours=0), event(hours=-1), event(701, hours=24), event(702, hours=23)], 7: cup}
        data = self.collect(rows, 1)
        self.assertEqual([row[0] for row in data["games"]], [702])
        self.assertEqual(data["guests"], [])
        for days in (0, 91, True):
            with self.assertRaises(ValueError):
                self.collect(rows, days)

    def test_sanitized_guest_used_once_across_two_matches(self):
        cup = [event(901, 1, 42, 3), event(900, 2, 42, 2)]
        for item in cup:
            guest = item["competitions"][0]["competitors"][0]["team"]
            guest.update(displayName="Bödø / Glimt  🚩 " * 6, abbreviation="b.O-dO!")
        data = self.collect({7: cup + [deepcopy(cup[0])]})
        self.assertEqual([row[0] for row in data["games"]], [900, 901])
        self.assertEqual(len(data["guests"]), 1)
        tid, name, code = data["guests"][0]
        self.assertEqual((tid, code), (42, "BODO"))
        self.assertTrue(name.startswith("Bodo / Glimt"))
        self.assertLessEqual(len(name.encode("ascii")), 32)
        self.assertEqual(feed.guest_label({"displayName": "FC Zürich"})[1], "FCZ")
        with self.assertRaises(ValueError):
            feed.guest_label({"displayName": "  ", "abbreviation": "ABC"})

    def test_wrong_geography_or_team_id_fails(self):
        bad = event(701, 1, 42)
        bad["competitions"][0]["competitors"][0]["id"] = "45"
        for index, item in [(6, event(701, 3, 2)), (7, event(701, 4, 68)),
                            (8, event(701, 1, 3)), (7, bad)]:
            with self.subTest(index=index), self.assertRaises(ValueError):
                self.collect({index: [item]})

    def test_inconsistent_guests_conflicting_ids_and_club_overlap(self):
        second = event(701, 1, 82, 2)
        second["competitions"][0]["competitors"][0]["team"]["displayName"] = "Different club"
        for rows in [{7: [event(700, 1, 82), second]}, {0: [event()], 7: [event(700, 1, 82, 3)]},
                     {0: [event()], 8: [event(701, 2, 88)]}]:
            with self.assertRaises(ValueError):
                self.collect(rows)

    def test_empty_partial_or_wrong_month_cannot_replace_good_data(self):
        good = self.collect({0: [event()]})
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            feed.publish(good, folder)
            prior = (folder / "matches.json").read_bytes()
            for fault in ("partial", "empty", "month", "slug", "limit", "offline"):
                def request(slug, month):
                    data = provider({} if fault == "empty" else {0: [event()]})(slug, month)
                    if slug == "ksa.1" and month == DECEMBER:
                        if fault == "partial":
                            data["events"] = []
                        if fault == "month":
                            data["events"] = [event(hours=400)]
                        if fault == "slug":
                            data["leagues"][0]["slug"] = "fra.1"
                        if fault == "limit":
                            data["events"] *= feed.MONTH_LIMIT
                    if slug == "ksa.kings.cup" and fault == "offline":
                        raise OSError("unavailable")
                    return data
                with self.subTest(fault=fault), self.assertRaises((ValueError, OSError)):
                    feed.publish(feed.collect(NOW, CLUBS, request), folder)
                self.assertEqual((folder / "matches.json").read_bytes(), prior)

    def test_payload_limits_and_no_changes_to_v1(self):
        with patch.object(feed, "MAX_GAMES", 1), self.assertRaises(ValueError):
            self.collect({0: [event(), event(701, hours=2)]})
        with patch.object(feed, "MAX_GUESTS", 1), self.assertRaises(ValueError):
            self.collect({7: [event(700, 1, 93), event(701, 2, 94, 2)]})
        data = self.collect({7: [event(700, 1, 90)]})
        with tempfile.TemporaryDirectory() as temporary:
            folder = Path(temporary)
            (folder / "schedule.json").write_bytes(b"v1")
            self.assertTrue(feed.publish(data, folder))
            self.assertFalse(feed.publish(dict(data, at=data["at"] + 5), folder))
            with self.assertRaises(ValueError):
                feed.publish(dict(data, at=data["at"] - 1), folder)
            change = dict(data, guests=[[90, "New label", "NEW"]])
            self.assertTrue(feed.publish(change, folder))
            with patch.object(feed, "MAX_BYTES", 10), self.assertRaises(ValueError):
                feed.publish(data, folder)
            self.assertEqual(json.loads((folder / "matches.json").read_bytes()), change)
            self.assertEqual((folder / "schedule.json").read_bytes(), b"v1")

    @patch.object(feed.time, "sleep")
    @patch.object(feed, "build_opener")
    def test_monthly_gzip_response_and_retry(self, opener, sleep):
        response = MagicMock()
        response.status = 200
        response.headers.get_content_type.return_value = "application/json"
        response.read.return_value = gzip.compress(b'{"events":[]}')
        client = opener.return_value
        client.open.side_effect = [OSError("timeout"), response]
        response.__enter__.return_value = response
        self.assertEqual(feed.fetch("ksa.1", DECEMBER), {"events": []})
        self.assertIn("dates=202612&limit=300", client.open.call_args[0][0].full_url)
        self.assertEqual(client.open.call_count, 2)


if __name__ == "__main__":
    unittest.main()
