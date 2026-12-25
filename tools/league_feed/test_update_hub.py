"""Offline SPORTVISION tables, scorers, final selection and publication tests."""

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

import update_hub as hub


NOW = dt.datetime(2026, 12, 23, 12, tzinfo=hub.UTC)
CLUBS = {i+1: i//2 for i in range(12)}


def stamp(instant=NOW):
    return instant.strftime("%Y-%m-%dT%H:%M:%SZ")


def table(index=0):
    def entry(rank):
        return {"team": {"id": str(2*index+rank)},
                "stats": [{"name": "gamesPlayed", "value": 12.0},
                          {"name": "pointDifferential", "value": 5 if rank == 1 else -2},
                          {"name": "points", "value": 23 if rank == 1 else -1},
                          {"name": "rank", "value": rank}]}
    return {"uid": f"s:600~l:{700+index}", "children": [
        {"standings": {"season": 2026, "name": "overall", "entries": [entry(2), entry(1)]}}]}


def scorers(index=0, totals=(2, 6, 6, 3)):
    def player(i, goals):
        return {"value": float(goals), "athlete": {
            "id": str(500+i), "team": {"id": str(index*2+1+i%2)},
            "displayName": f"André Bødø {i}",
            "statistics": [{"name": "totalGoals", "value": goals}]}}
    return {"season": {"year": 2026}, "status": "success", "timestamp": stamp(),
            "league": {"slug": hub.LEAGUES[index], "id": str(700+index)},
            "stats": [{"name": "goalsLeaders", "leaders": [player(i,g) for i,g in enumerate(totals)]}]}


def request(slug, section):
    index = hub.LEAGUES.index(slug)
    return table(index) if section == "tables" else scorers(index)


def match(eid, home, away, days=1, status="STATUS_FULL_TIME", pens=None):
    when = stamp(NOW - dt.timedelta(days=days))
    state = {"type": {"name": status, "state": "post", "completed": True}}
    sides = []
    for i, (role, team) in enumerate((("home", home), ("away", away))):
        side = {"homeAway": role, "id": str(team), "score": str(i),
                "team": {"id": str(team), "displayName": f"Club {team}", "abbreviation": f"T{team}"}}
        if pens:
            side["shootoutScore"] = pens[i]
        sides.append(side)
    part = {"id": str(eid), "date": when, "competitors": sides[::-1], "status": deepcopy(state)}
    return {"id": str(eid), "date": when, "status": state, "competitions": [part]}


def monthly(rows):
    def fixture(slug, month):
        index = hub.COMPETITIONS.index(slug)
        events = [r for r in rows.get(index, ()) if r["date"].startswith(month.strftime("%Y-%m-"))]
        dates = list({e["date"] for e in events})
        return {"leagues": [{"slug": slug, "id": str(700+index), "season": {"year": 2026},
                             "calendar": dates, "calendarType": "day" if index < 6 else "list"}],
                "events": events}
    return fixture


class HubTests(unittest.TestCase):
    def setUp(self):
        captured = contextlib.redirect_stdout(io.StringIO())
        captured.__enter__()
        self.addCleanup(captured.__exit__, None, None, None)

    def test_all_six_leagues_and_three_cups(self):
        rows = {i: [match(900+i, i*2+1, i*2+2)] for i in range(6)}
        rows.update({6: [match(502, 3, 901, 2)], 7: [match(503, 88, 1, 3)], 8: [match(504, 2, 1, 4)]})
        req = MagicMock(side_effect=request)
        scores = MagicMock(side_effect=monthly(rows))
        d = hub.collect(NOW, CLUBS, req, scores)
        self.assertEqual((req.call_count, scores.call_count), (12, 36))
        self.assertEqual((len(d["tables"]), len(d["scorers"]), len(d["games"])), (12, 24, 9))
        self.assertEqual(d["tables"][:2], [[0, 1, 1, 12, 5, 23], [0, 2, 2, 12, -2, -1]])
        self.assertEqual(d["scorers"][0], [0, 1, 2, "Andre Bodo 1", 6])
        self.assertEqual(d["guests"], [[88, "Club 88", "T88"], [901, "Club 901", "T901"]])
        self.assertEqual(d["games"][0][0], 905)
        self.assertEqual(d["games"][0][2:], [5, 11, 12, 0, 1, -1, -1])
        self.assertEqual(json.loads(hub.encode(d)), d)

    def test_rolling_five_is_a_union_not_five_per_competition(self):
        league = [match(i, 1, 2, i) for i in range(1, 9)]
        rows = {0: league + [deepcopy(league[0])], 7: [match(90, 1, 87, 0), match(91, 91, 92, 1),
                                                     match(92, 1, 96, 60)]}
        d = hub.collect(NOW, CLUBS, request, monthly(rows))
        self.assertEqual([r[0] for r in d["games"]], [90, 1, 2, 3, 4, 5])
        self.assertEqual(d["guests"], [[87, "Club 87", "T87"]])

    def test_excludes_future_unfinished_cancelled_and_old_games(self):
        live = match(55, 1, 2, 1)
        live["status"]["type"].update(state="in", completed=False)
        rows = {0: [match(11,1,2,91), match(12,1,2,90), match(13,1,2,-1),
                    match(14,1,2,2,"STATUS_CANCELLED"), live]}
        self.assertEqual([r[0] for r in hub.collect(NOW, CLUBS, request, monthly(rows))["games"]], [12])
        with self.assertRaises(ValueError):
            hub.collect(NOW, CLUBS, request, monthly({}))

    def test_prefer_final_score_and_preserve_two_leg_shootout(self):
        final = match(66, 3, 4, status="STATUS_FINAL_PEN", pens=(1, 4))
        self.assertEqual(hub.result(final, 6, CLUBS)[0][3:], [3, 4, 0, 1, 1, 4])
        extra = match(67, 1, 2, status="STATUS_FINAL_AET")
        self.assertEqual(hub.result(extra, 7, CLUBS)[0][5:], [0, 1, -1, -1])
        for pair in (None, (3, 3), (101, 2), (False, 0)):
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                hub.result(match(66, 1, 2, status="STATUS_FINAL_PEN", pens=pair), 8, CLUBS)

    def test_rejects_conflicting_identity_status_or_score(self):
        for issue in ("role", "team", "score", "date", "status", "event_id"):
            m = match(700, 1, 2)
            part = m["competitions"][0]
            side = part["competitors"][0]
            if issue == "role":
                side["homeAway"] = "home"
            elif issue == "team":
                side["team"]["id"] = "102"
            elif issue == "score":
                side["score"] = "1.5"
            elif issue == "date":
                part["date"] = stamp()
            elif issue == "status":
                part["status"]["type"]["completed"] = False
            else:
                part["id"] = "123"
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                hub.result(m, 0, CLUBS)
        for league, m in [(0,match(1,1,3)), (6,match(1,1,77)), (8,match(1,3,77))]:
            with self.assertRaises(ValueError):
                hub.result(m, league, CLUBS)
        for rows in [{0:[match(1,1,2),match(1,1,2,2)]}, {0:[match(1,1,2),match(2,1,2)]}]:
            with self.assertRaises(ValueError):
                hub.collect(NOW, CLUBS, request, monthly(rows))

    def test_incomplete_table_wrong_season_and_duplicate_ranks_rejected(self):
        for issue in ("uid", "season", "entry", "club", "rank", "fraction", "missing", "boolean"):
            data = table()
            t = data["children"][0]["standings"]
            row = t["entries"][0]
            if issue == "uid":
                data["uid"] = "s:600~l:999"
            elif issue == "season":
                t["season"] = 2024
            elif issue == "entry":
                t["entries"].pop()
            elif issue == "club":
                row["team"]["id"] = "1"
            elif issue == "rank":
                row["stats"][-1]["value"] = 1
            elif issue == "fraction":
                row["stats"][0]["value"] = 1.5
            elif issue == "missing":
                row["stats"].pop()
            else:
                row["stats"][0]["value"] = False
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                hub.table_rows(data, 0, CLUBS, 700, 2026)

    def test_scorers_ties_transfers_and_cutoff(self):
        def get(data):
            return hub.scorer_rows(data, 0, CLUBS, 700, 2026, NOW)
        self.assertEqual([r[1] for r in get(scorers())], [1,1,3,4])
        self.assertEqual(len(get(scorers(totals=list(range(30,11,-1))+[8]*4+[7]))), 23)
        self.assertEqual(len(get(scorers(totals=list(range(30,11,-1))+[8]*14))), 19)
        self.assertEqual(len(get(scorers(totals=[1]*50))), 30)
        moved = scorers()
        moved["stats"][0]["leaders"][0]["athlete"]["team"]["id"] = "3"
        self.assertEqual(len(get(moved)), 3)

    def test_mismatched_leaders_invalid_goals_stale_data(self):
        for issue in ("slug", "time", "season", "conflict", "negative", "duplicate", "missing"):
            data = scorers()
            rows = data["stats"][0]["leaders"]
            if issue == "slug":
                data["league"]["slug"] = "eng.1"
            elif issue == "time":
                data["timestamp"] = stamp(NOW-dt.timedelta(days=2))
            elif issue == "season":
                data["season"]["year"] = 2025
            elif issue == "conflict":
                rows[0]["value"] = 9
            elif issue == "negative":
                rows[0]["value"] = -1
            elif issue == "duplicate":
                rows[0]["athlete"]["id"] = rows[1]["athlete"]["id"]
            else:
                rows.clear()
            with self.subTest(issue=issue), self.assertRaises(ValueError):
                hub.scorer_rows(data, 0, CLUBS, 700, 2026, NOW)

    def test_atomic_publish_freshness_and_rollback(self):
        d = hub.collect(NOW, CLUBS, request, monthly({0: [match(3,1,2)]}))
        with tempfile.TemporaryDirectory() as tmp:
            dest = Path(tmp)
            self.assertTrue(hub.publish(d, dest))
            original = (dest/"league-hub.json").read_bytes()
            self.assertFalse(hub.publish(dict(d, at=d["at"]+1799), dest))
            with self.assertRaises(ValueError):
                hub.publish(dict(d, at=d["at"]-1), dest)
            with patch.object(hub.os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
                hub.publish(dict(d, at=d["at"]+1800), dest)
            self.assertEqual((dest/"league-hub.json").read_bytes(), original)
            self.assertEqual(len(list(dest.iterdir())), 1)
            self.assertTrue(hub.publish(dict(d, at=d["at"]+1800), dest))
            latest = json.loads((dest/"league-hub.json").read_bytes())
            self.assertEqual(latest["at"], d["at"]+1800)
            self.assertEqual(latest["tables"], d["tables"])
            # A result change has no cooldown. A subsequent scheduled run
            # after 5 h 28 min must also publish if the table is unchanged.
            newer = deepcopy(latest)
            newer["at"] += 1
            newer["games"][0][5] += 1
            self.assertTrue(hub.publish(newer, dest))
            self.assertTrue(hub.publish(dict(newer, at=newer["at"]+19680), dest))
        with self.assertRaises(ValueError):
            hub.encode({"padding":"a"*hub.MAX_BYTES})

    @patch("update_hub.time.sleep")
    def test_interrupted_collection_never_renews_last_good_feed(self, sleep):
        real = monthly({0: [match(3,1,2)]})
        d = hub.collect(NOW, CLUBS, request, real)
        calls = []
        def transient(slug, month):
            calls.append(slug)
            if len(calls) == 1:
                raise hub.IncompleteRead(b"partial")
            return real(slug, month)
        self.assertEqual(hub.collect(NOW, CLUBS, request, transient), d)
        sleep.assert_called_once_with(3)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            hub.publish(d, path)
            with patch("sys.argv", ["update_hub.py", "--output-dir", tmp]), \
                    patch.object(hub.base, "catalog", return_value=CLUBS), \
                    patch.object(hub, "collect", side_effect=RuntimeError("provider unavailable")), \
                    self.assertRaises(RuntimeError):
                hub.main()
            self.assertEqual((path/"league-hub.json").read_bytes(), hub.encode(d))

    @patch("update_hub.time.sleep")
    @patch("update_hub.build_opener")
    def test_https_fixed_paths_gzip_size_and_content_type(self, opener, sleep):
        response = opener.return_value.open.return_value.__enter__.return_value
        response.status = 200
        response.headers.get_content_type.return_value = "application/json"
        response.read.return_value = gzip.compress(b'{"ok":1}')
        self.assertEqual(hub.fetch("ksa.1","scorers"), {"ok":1})
        req = opener.return_value.open.call_args.args[0]
        self.assertEqual(req.full_url,"https://site.api.espn.com/apis/site/v2/sports/soccer/ksa.1/statistics")
        response.read.return_value = gzip.compress(b'a'*(hub.matches.MAX_RESPONSE+1))
        with self.assertRaises(ValueError):
            hub.fetch("eng.1","tables")
        response.headers.get_content_type.return_value = "text/html"
        with self.assertRaises(ValueError):
            hub.fetch("eng.1","tables")
        with self.assertRaises(ValueError):
            hub.fetch("../example.invalid","scorers")
