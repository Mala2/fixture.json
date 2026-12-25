# SPORTVISION 2.7 league hub

The updater builds one public `league-hub.json` for every display. Favorite selection and filtering happen on the device. This is a separate feed from `fixture.json`, `schedule.json` and `matches.json`. It contains no network settings, location data, owner IDs or personal selections.

## Run from the project root

Python 3.12 is used by the workflow. Only the standard library and the adjacent schedule helpers are needed.

```sh
python3 -B -m unittest discover -s tools/league_feed -p 'test_update_hub.py'
python3 -B tools/league_feed/update_hub.py --output-dir /tmp/sportvision-hub
```

The second command reads public ESPN data and writes the hub to the named local directory. For the fixture repository, omit `--output-dir` to place the file at the root. The updater never pushes commits itself.

## Data format

All arrays use the same domestic league order as `tools/club_catalog/clubs.json`. Indices 0–5 are the Saudi, English, Spanish, Italian, German and French top divisions. The results array adds indices 6–8 for UEFA Champions League, AFC Champions League Elite and Saudi King's Cup.

| Field | Value |
| --- | --- |
| `v` | Integer schema version 1 |
| `at` | UTC Unix seconds at the start of collection |
| `tables` | Rows of [league, rank, club ID, games played, goal difference, points] in league and rank order |
| `scorers` | Rows of [league, rank, club ID, player name, goals] in league and rank order |
| `games` | Rows of [event ID, kickoff UTC seconds, competition, home ID, away ID, home score, away score, home shootout score, away shootout score] in descending kickoff and event ID order |
| `guests` | Rows of [ID, display name, short code] for non-catalog cup opponents, sorted by ID |

- Tables use the provider's overall standings with official rank, goal difference and points. No new tiebreakers or points formula are applied. The table must contain every catalog club for that league exactly once.
- Goal leaders use current-season league goals. Tied players share their rank, such as 1, 2, 2, 4. The top 20 positions include tied players up to the 30-name device limit. A tie that would overflow the limit is omitted as a group, except a first-place tie exceeding 30 which is capped at 30. Entries without an attributable current in-league team are excluded. Player names are folded to printable ASCII and limited to 36 bytes.
- Recent completed matches cover the prior 90 days. The feed holds the **union** of the most recent five results per catalog team, with each event ID appearing once. A club can occur in more than five rows if an opponent needs an older result. Take the first five matching rows for the chosen club. A club may have fewer than five eligible results at a season break.
- Both shootout fields are `-1` if no kicks were taken. Otherwise the shootout determines the winner. A two-leg knockout can go to penalties even with different scores on the night. Keep the scores and shootout totals separate. Exhibition games, forfeits without a recognized final status, live games, postponements, cancelled games and events outside the nine covered competitions are excluded.
- The file is limited to 112 KiB, 570 distinct results and 160 guest opponents. The reference capture under `mock/` is a point-in-time snapshot, not a permanent test expectation.

## Sources and operational behavior

For each domestic league the collector reads the ESPN [standings](https://site.api.espn.com/apis/v2/sports/soccer/ksa.1/standings) and [goalsLeaders statistics](https://site.api.espn.com/apis/site/v2/sports/soccer/ksa.1/statistics). For all nine competitions it uses the existing [monthly scoreboard](https://site.api.espn.com/apis/site/v2/sports/soccer/ksa.1/scoreboard?dates=202612&limit=300) reader. Links use the Saudi league as the example. The collector verifies league identities and seasons against the current scoreboard, checks the statistics timestamp, rejects truncated scoreboards, inconsistent IDs or malformed totals, and uses bounded verified HTTPS responses. The published file holds the resulting rows, with no raw ESPN payloads.

The workflow in `.github/workflows/update-hub.yml` is scheduled at minute 37 of every hour UTC on the main branch and supports manual dispatch. GitHub may delay scheduled runs. Changed data is published immediately by a successful run. After a complete successful collection, identical data is published again if the previous verification is at least 30 minutes old. This limits duplicate runs without skipping an hourly validation. The timestamp records the collection, not the time of the last goal or a guarantee that the provider has updated the table. Failed runs never advance it. A workflow validates the candidate before replacing the file and stages only `league-hub.json`. Older candidates are rejected.

If any provider is unavailable, the standings are incomplete, a new season has no leaders yet or a team has entered a division without a matching catalog update, the run fails and preserves the previous feed. Review source availability and season membership before updating the catalog. ESPN's public JSON fields can change. Confirm data redistribution rights before commercial deployment.
