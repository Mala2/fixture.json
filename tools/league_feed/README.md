# Multi-club schedule

Run from the project root with Python 3.9 or later. The updater uses the
standard library, no credentials, and no device settings.

```sh
python3 -B -m unittest discover -s tools/league_feed -p 'test_*.py'
python3 -B tools/league_feed/update_schedule.py --catalog tools/club_catalog/clubs.json --output-dir .
```

The output is `schedule.json`. Version 1 uses an integer `v`, the publication
time `at` in Unix seconds UTC, and a `games` array. Each row holds six fields
in the following order.

| Position | Value |
|---|---|
| 0 | ESPN event ID |
| 1 | Scheduled kickoff in Unix seconds UTC |
| 2 | Zero-based league index from the club catalog |
| 3 | Home club ESPN ID |
| 4 | Away club ESPN ID |
| 5 | Venue, up to 48 ASCII bytes, or an empty string if unavailable |

The league order is Saudi Arabia, England, Spain, Italy, Germany and France.
The [ESPN soccer scoreboard](https://www.espn.com/soccer/scoreboard) is queried
for the current calendar and the match days in a rolling 28-day UTC window.
Only these domestic leagues are included. Cups and continental fixtures are
outside this feed. This is an unofficial integration with a public scoreboard.
The endpoint may change. Verify distribution rights and select a licensed
provider before commercial use.

The updater excludes unconfirmed kickoff times, past kickoffs, cancellations,
postponements and unknown clubs. A promoted club needs a catalog update. Any
failed request, conflicting event, or invalid calendar aborts the publication.
The output is limited to 450 games and 48 KiB. Replacement is atomic and
unchanged data gets a fresh publication timestamp after a day. A fixture that
involves two favorites appears once. The device makes the final selection
locally and never uploads the user's favorites.
