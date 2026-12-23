# SPORTVISION match feed v2

The `update-matches.yml` workflow refreshes `matches.json` every six hours. The six-league `schedule.json` workflow and the single-club `fixture.json` feed continue independently. No device identifiers or favorite selections are sent to the publisher.

## Local verification

Run these commands from the repository root with Python 3.9 or later. The tests are offline. The publisher fetches public ESPN scoreboards and writes only `matches.json` in the designated directory.

```sh
python3 -B -m unittest discover -s tools/league_feed -p 'test_update_matches.py'
python3 -B tools/league_feed/update_matches.py --output-dir /tmp/sportvision-preview
```

By default the publisher uses `tools/club_catalog/clubs.json` and 90 rolling days. For a smaller preview in another directory, pass `--days 28`. A custom catalog can be provided with `--catalog PATH`.

## Wire format

The compact ASCII JSON object contains `v` (2), `at` (generation time in UTC Unix seconds), `games` and `guests`. Each game is `[eventId, kickoffUtcSeconds, competition, homeId, awayId, venue]`. Rows are sorted by kickoff then event ID. Venue names use at most 48 ASCII bytes.

| Index | ESPN competition |
| --- | --- |
| 0 | Saudi Pro League · `ksa.1` |
| 1 | Premier League · `eng.1` |
| 2 | LaLiga · `esp.1` |
| 3 | Serie A · `ita.1` |
| 4 | Bundesliga · `ger.1` |
| 5 | Ligue 1 · `fra.1` |
| 6 | UEFA Champions League · `uefa.champions` |
| 7 | AFC Champions League Elite · `afc.champions` |
| 8 | Saudi King's Cup · `ksa.kings.cup` |

League games require both teams in their catalog league. Cup games need at least one catalog team. Catalog participants must be European for UEFA or Saudi for AFC and King's Cup. Each unknown cup opponent appears once in `guests` as `[id, englishName, code]`, with a name up to 32 ASCII bytes and a 2–5 character uppercase alphanumeric code. Guests are for display only.

## Source and recovery

The publisher requests one scoreboard per competition per calendar month. Only future fixtures with an explicit valid kickoff, a scheduled status and two identified participants are included. A postponed match, an unconfirmed time, or a round still awaiting its draw stays off the display until the source provides it. Announced fixtures can change later.

Empty months are normal for seasonal competitions. The publisher checks domestic matchdays against the provider calendar, rejects missing or truncated responses, and rejects conflicting event IDs or overlapping kickoffs for one team. A failed run or an entirely empty result leaves the last file in place. The payload is limited to 1,200 games, 128 guests and 112 KiB. Updates are written atomically. An unchanged feed refreshes its generation time at most once per day.
