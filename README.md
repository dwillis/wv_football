## West Virginia High School Football Scores

A scraper for high school football games published by https://wvtailgatecentral.com/, the resulting data, and a page (`index.html`) showing how margins of victory have changed.

### Usage

Requires Python 3.12 or later, `requests` and `bs4` (`pipenv install`).

```bash
python scraper.py                        # current season
python scraper.py --years 2020-2022,2024 # chosen seasons
python scraper.py --all                  # every season since 2009 the site allows
python -m unittest                       # tests
```

Runs are safe to repeat. New games are added, corrected scores and renamed teams are updated in place, and games the site no longer lists are kept. If a season cannot be fetched, its existing data is left alone and the exit code is 1.

The scraper follows the site's `robots.txt`: it waits the requested time between pages (60 seconds at the time of writing), skips seasons in disallowed folders, and stops as soon as the site refuses a request.

### Data

`scores.csv` has one row per completed game:

| Column | Meaning |
| --- | --- |
| `year`, `date`, `day_of_week` | Season, and when the game was played |
| `home_team`, `home_team_score`, `home_team_state` | Home team; the state comes from the name, e.g. "(OH)", and defaults to WV |
| `visiting_team`, `visiting_team_score`, `visiting_team_state` | Visiting team |
| `differential`, `total_points` | Margin and combined score |
| `winner`, `loser` | Empty for ties |
| `overtimes` | Number of overtime periods |
| `home_team_known` | `no` if the site marked neither team as home, as at neutral-site finals; the order is then arbitrary |
| `notes` | Anything else the site lists for the game |

`overtimes`, `home_team_known` and `notes` are empty for games that have not been scraped since those columns were added.

`schedule.csv` lists games the site shows without a final score, for the seasons scraped.

A school the site has listed under two names appears under its current one throughout. So far that is only Chapmanville, now Chapmanville Regional; add others to `RENAMED_TEAMS` in `scraper.py`. Schools that merged into a new one keep separate histories.

### Coverage

The data starts in 2009.

- 2017 is missing; it was not available on the site.
- 2009-2016 stop in early November, so they have no playoff games. `robots.txt` now puts most of those seasons off limits, so the scraper cannot fill the gap.
