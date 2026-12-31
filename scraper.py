"""Scrape West Virginia high school football scores from wvtailgatecentral.com.

    python scraper.py                   # refresh the current season
    python scraper.py --all             # refresh every season since 2009
    python scraper.py --years 2009-2016,2023

Completed games are merged into scores.csv, so re-running never duplicates a
game and never drops one the site has stopped listing. Games without a final
score (upcoming, cancelled, forfeits with no score) go to schedule.csv.

The scraper follows the site's robots.txt: it skips seasons that are off limits,
waits the requested time between pages and stops if the site refuses a request.
"""

import argparse
import csv
import logging
import os
import re
import sys
import tempfile
import time
from collections import Counter
from datetime import date, datetime
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit
from urllib.robotparser import RobotFileParser

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("scraper")

FIRST_SEASON = 2009
BASE_URL = "https://wvtailgatecentral.com"
USER_AGENT = "wv-football-scraper"
DEFAULT_DELAY = 60  # seconds between pages if robots.txt does not say
# July-January, so that playoffs and any late make-up games are included.
SCHEDULE_PATH = (
    "/hs/fb{year}/week_schedule.php?startdate={year}-07-01&enddate={next_year}-01-31"
)
INDEX_PATH = "/hs/fb{year}/showstandings.php"

# The first nine columns are the original layout; new ones are only appended.
SCORE_FIELDS = [
    "year", "date", "home_team", "home_team_score", "home_team_state",
    "visiting_team", "visiting_team_score", "visiting_team_state", "differential",
    "day_of_week", "winner", "loser", "total_points", "overtimes", "home_team_known",
    "notes",
]
SCHEDULE_FIELDS = [
    "year", "date", "home_team", "home_team_state", "visiting_team",
    "visiting_team_state", "day_of_week", "home_team_known", "status", "notes",
]

STATES = set(
    "AL AK AZ AR CA CO CT DE DC FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS "
    "MO MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY "
    "ON CN QC BC AB".split()
)
# Schools the site has listed under more than one name: {old name: current name}.
# Only for the same school renamed, not for schools that merged into a new one.
RENAMED_TEAMS = {"Chapmanville": "Chapmanville Regional"}
STATE_TYPOS = {"A": "PA"}  # the site lists "Central Valley (A)"


class ScrapeError(Exception):
    """A season could not be fetched or understood."""


class RefusedError(ScrapeError):
    """The site declined the request, so no more should be sent."""


def clean(text):
    return re.sub(r"\s+", " ", text.replace("\xa0", " ")).strip()


def state_from_team(team):
    """State from a trailing "(OH)"; the closing parenthesis is sometimes missing."""
    match = re.search(r"\(\s*([A-Za-z]{1,2})\s*\)?\s*$", team)
    if not match:
        return "WV"
    code = match.group(1).upper()
    code = STATE_TYPOS.get(code, code)
    if code not in STATES:
        log.warning("Unknown state code in team name %r; treating as WV", team)
        return "WV"
    return code


def parse_date(text, year):
    text = clean(text)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y"):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            pass
    return None


def parse_score(text):
    match = re.fullmatch(r"\d{1,3}", clean(text))
    return int(match.group()) if match else None


def add_derived(game):
    """Fill in every column that can be calculated from the others."""
    for side in ("home_team", "visiting_team"):
        game[side] = RENAMED_TEAMS.get(game[side], game[side])
    home, away = int(game["home_team_score"]), int(game["visiting_team_score"])
    teams = game["home_team"], game["visiting_team"]
    winner, loser = ("", "") if home == away else teams if home > away else teams[::-1]
    game.update(
        home_team_state=state_from_team(teams[0]),
        visiting_team_state=state_from_team(teams[1]),
        differential=abs(home - away),
        total_points=home + away,
        winner=winner,
        loser=loser,
        day_of_week=date.fromisoformat(game["date"]).strftime("%A"),
    )
    return game


def parse_row(cells, headers, year):
    """Turn cells (date, team, score, team, score, extras...) into a game, or None."""
    if len(cells) < 5:
        return None
    game_date = parse_date(cells[0], year)
    first, second = cells[1], cells[3]
    if not game_date or not first or not second:
        return None

    # "**" marks the home team. Without it, keep the listed order and say so.
    home_first = "**" in first or "**" not in second
    known = ("**" in first) != ("**" in second)
    sides = [(clean(first.replace("**", "")), cells[2]),
             (clean(second.replace("**", "")), cells[4])]
    sides = [(RENAMED_TEAMS.get(name, name), score) for name, score in sides]
    (home, home_score), (away, away_score) = sides if home_first else sides[::-1]

    notes, overtimes = [], 0
    for i, value in enumerate(cells[5:], start=5):
        overtime = re.fullmatch(r"(\d*)\s*OT", value, re.IGNORECASE)
        if overtime:
            overtimes = int(overtime[1] or 1)
        elif value:
            label = headers[i] if i < len(headers) else ""
            notes.append(f"{label}: {value}" if label else value)

    game = {
        "year": year,
        "date": game_date,
        "home_team": home,
        "home_team_score": parse_score(home_score),
        "visiting_team": away,
        "visiting_team_score": parse_score(away_score),
        "overtimes": overtimes,
        "home_team_known": "yes" if known else "no",
        "notes": "; ".join(notes),
    }
    if game["home_team_score"] is not None and game["visiting_team_score"] is not None:
        return add_derived(game)

    texts = [clean(t) for t in (home_score, away_score)]
    game.update(
        home_team_state=state_from_team(home),
        visiting_team_state=state_from_team(away),
        day_of_week=date.fromisoformat(game_date).strftime("%A"),
        status=" / ".join(dict.fromkeys(t for t in texts if t)) or "no score",
    )
    return game


def is_final(game):
    return "status" not in game


def parse_schedule(html, year):
    """Return every game on a schedule page, whichever table it is in."""
    soup = BeautifulSoup(html, "html.parser")
    if not soup.find("table"):
        raise ScrapeError("no table on the page")
    games, skipped = {}, 0
    for table in soup.find_all("table"):
        headers = []
        for row in table.find_all("tr"):
            if row.find_parent("table") is not table:
                continue  # belongs to a nested table, handled on its own
            cells = [clean(c.get_text(" ")) for c in
                     row.find_all(["td", "th"], recursive=False)]
            game = parse_row(cells, headers, year)
            if game:
                games[game_key(game)] = game
            elif not headers and cells:
                headers = cells
            elif len(cells) >= 5 and any(cells):
                skipped += 1
                log.warning("%s: could not read row %s", year, cells)
    if skipped:
        log.warning("%s: skipped %d unreadable rows", year, skipped)
    return list(games.values())


class Site:
    """Fetches pages at the pace, and only from the folders, robots.txt allows."""

    def __init__(self, base_url=BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        # Retry dropped connections and server errors only, never a refusal.
        retry = Retry(total=2, backoff_factor=DEFAULT_DELAY, raise_on_status=False,
                      status_forcelist=(500, 502, 503, 504), respect_retry_after_header=True)
        self.session.mount("http://", HTTPAdapter(max_retries=retry))
        self.session.mount("https://", HTTPAdapter(max_retries=retry))
        self.session.headers["User-Agent"] = USER_AGENT
        self.last_request = None
        self.delay = DEFAULT_DELAY
        self.robots = self.load_robots()

    def get(self, path):
        if self.last_request is not None:
            time.sleep(max(0, self.last_request + self.delay - time.monotonic()))
        log.info("Fetching %s%s", self.base_url, path)
        try:
            response = self.session.get(self.base_url + path, timeout=(10, 60))
        except requests.RequestException as error:
            raise ScrapeError(error) from error
        finally:
            self.last_request = time.monotonic()
        if 400 <= response.status_code < 500 and response.status_code not in (404, 410):
            raise RefusedError(f"the site refused the request (HTTP {response.status_code})")
        return response

    def load_robots(self):
        response = self.get("/robots.txt")
        robots = RobotFileParser()
        if response.status_code in (404, 410):
            robots.parse([])
            return robots
        if not response.ok:
            raise ScrapeError(f"could not read robots.txt (HTTP {response.status_code})")
        # An empty "Disallow:" adds no restriction, but RobotFileParser would let
        # it override the rules that follow it.
        robots.parse(line for line in response.text.splitlines()
                     if not re.fullmatch(r"\s*disallow:\s*(#.*)?", line, re.IGNORECASE))
        self.delay = robots.crawl_delay(USER_AGENT) or DEFAULT_DELAY
        return robots

    def allows(self, year):
        return self.robots.can_fetch(USER_AGENT, self.base_url + season_path(year))

    def fetch_page(self, path):
        response = self.get(path)
        if not response.ok:
            raise ScrapeError(f"HTTP {response.status_code} for {path}")
        return response.text

    def fetch_season(self, year):
        response = self.get(season_path(year))
        if response.ok:
            return parse_schedule(response.text, year)
        if response.status_code not in (404, 410):
            raise ScrapeError(f"HTTP {response.status_code}")
        log.info("%s: no schedule at the usual address; checking the season's index", year)
        return self.fetch_from_index(year)

    def fetch_from_index(self, year):
        """Collect a season from the links on its index page."""
        index = INDEX_PATH.format(year=year)
        links = [path for path in schedule_links(self.fetch_page(index), index)
                 if self.robots.can_fetch(USER_AGENT, self.base_url + path)]
        if not links:
            raise ScrapeError(f"no week or playoff links on {index}")
        log.info("%s: found %d schedule links, such as %s", year, len(links), links[0])

        # If the links take dates, one request can cover the whole season.
        whole = whole_season_path(links[0], year)
        if whole and whole != season_path(year):
            try:
                games = parse_schedule(self.fetch_page(whole), year)
                if games:
                    return games
            except RefusedError:
                raise
            except ScrapeError as error:
                log.info("%s: %s; reading each week instead", year, error)

        log.info("%s: reading %d pages, about %d minutes", year, len(links),
                 round(len(links) * self.delay / 60))
        games, errors = {}, []
        for path in links:
            try:
                for game in parse_schedule(self.fetch_page(path), year):
                    games[game_key(game)] = game
            except RefusedError:
                raise
            except ScrapeError as error:
                log.warning("%s: skipped %s: %s", year, path, error)
                errors.append(path)
        if not games:
            raise ScrapeError("no games on any linked page")
        if errors:
            log.warning("%s: %d of %d pages could not be read; run again to retry",
                        year, len(errors), len(links))
        return list(games.values())


def season_path(year):
    return SCHEDULE_PATH.format(year=year, next_year=year + 1)


def schedule_links(html, index_path):
    """Paths of the "Week 1", "Playoffs First Round"... links in the same folder."""
    folder = index_path.rsplit("/", 1)[0] + "/"
    paths = []
    for link in BeautifulSoup(html, "html.parser").find_all("a", href=True):
        if re.match(r"(week\s*\d|playoff)", clean(link.get_text(" ")), re.IGNORECASE):
            url = urlsplit(urljoin(index_path, link["href"].strip()))
            path = url.path + (f"?{url.query}" if url.query else "")
            if path.startswith(folder) and path not in paths:
                paths.append(path)
    return paths


def whole_season_path(path, year):
    """The same page with its dates widened to the season, or None if it has none."""
    url = urlsplit(path)
    query = dict(parse_qsl(url.query))
    if not {"startdate", "enddate"} <= query.keys():
        return None
    query.update(startdate=f"{year}-07-01", enddate=f"{year + 1}-01-31")
    return f"{url.path}?{urlencode(query)}"


def game_key(game):
    """Identify a game regardless of which team is listed as home."""
    teams = sorted(game[k].casefold() for k in ("home_team", "visiting_team"))
    return (game["date"], *teams)


def merge_games(existing, scraped):
    """Add and update games. Returns (games, number added, number changed)."""
    merged = {game_key(g): g for g in existing}
    scraped_keys = {game_key(g) for g in scraped}

    # A renamed team changes the key. Recognise the old row by date, by both
    # scores and by the opponent, so that the game is not counted twice.
    def aliases(game):
        for side, other in (("home_team", "visiting_team"), ("visiting_team", "home_team")):
            yield (game["date"], game[side].casefold(),
                   int(game[side + "_score"]), int(game[other + "_score"]))

    old_by_alias = {}
    for key, game in merged.items():
        if key not in scraped_keys:
            for alias in aliases(game):
                old_by_alias[alias] = key

    added = changed = 0
    for game in scraped:
        key = game_key(game)
        old = merged.get(key)
        if old is None:
            old_key = next((old_by_alias[a] for a in aliases(game)
                            if old_by_alias.get(a) in merged), None)
            old = merged.pop(old_key) if old_key else None
        if old is None:
            added += 1
        elif any(str(old.get(f, "")) != str(game[f]) for f in SCORE_FIELDS[:9]):
            changed += 1
        merged[key] = game
    return list(merged.values()), added, changed


def read_csv(path):
    try:
        with open(path, newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))
    except FileNotFoundError:
        return []


def write_csv(path, fields, games):
    """Write through a temporary file so a crash cannot truncate the data."""
    games = sorted(games, key=lambda g: (int(g["year"]), g["date"], g["home_team"]))
    folder = os.path.dirname(os.path.abspath(path))
    fd, temp = tempfile.mkstemp(dir=folder, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fields, extrasaction="ignore", restval="",
                                    lineterminator="\n")
            writer.writeheader()
            writer.writerows(games)
        os.chmod(temp, 0o644)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise


def current_season(today=None):
    """The latest season to have started; January belongs to the previous one."""
    today = today or date.today()
    return today.year if today.month >= 7 else today.year - 1


def parse_years(text):
    years = set()
    for part in text.split(","):
        match = re.fullmatch(r"\s*(\d{4})(?:\s*-\s*(\d{4}))?\s*", part)
        if not match:
            raise argparse.ArgumentTypeError(f"not a year or range: {part!r}")
        start, end = int(match[1]), int(match[2] or match[1])
        if end < start:
            raise argparse.ArgumentTypeError(f"range runs backwards: {part!r}")
        years.update(range(start, end + 1))
    return sorted(years)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    which = parser.add_mutually_exclusive_group()
    which.add_argument("--years", type=parse_years, help="e.g. 2023 or 2009-2016,2023")
    which.add_argument("--all", action="store_true",
                       help=f"every season since {FIRST_SEASON}")
    parser.add_argument("--output", default="scores.csv")
    parser.add_argument("--schedule", default="schedule.csv")
    parser.add_argument("--base-url", default=BASE_URL)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")

    latest = current_season()
    years = args.years or (range(FIRST_SEASON, latest + 1) if args.all else [latest])
    scores = [add_derived(g) for g in read_csv(args.output)]
    schedule = read_csv(args.schedule)
    failed, off_limits = [], []
    try:
        site = Site(args.base_url)
    except ScrapeError as error:
        log.error("%s; nothing was updated", error)
        return 1

    for year in years:
        if not site.allows(year):
            off_limits.append(year)
            continue
        try:
            games = site.fetch_season(year)
            if not games:
                raise ScrapeError("the page lists no games")
        except RefusedError as error:
            log.error("%s: %s; stopping here", year, error)
            failed += [y for y in years if y >= year and site.allows(y)]
            break
        except ScrapeError as error:
            log.error("%s: %s; keeping existing data", year, error)
            failed.append(year)
            continue
        final = [g for g in games if is_final(g)]
        pending = [g for g in games if not is_final(g)]
        scores, added, changed = merge_games(scores, final)
        schedule = [g for g in schedule if int(g["year"]) != year] + pending
        unknown = sum(g["home_team_known"] == "no" for g in final)
        log.info("%s: %d final (%d new, %d changed), %d without a score, "
                 "%d with no home team marked",
                 year, len(final), added, changed, len(pending), unknown)
        # Save after each season so an interruption loses nothing.
        write_csv(args.output, SCORE_FIELDS, scores)
        write_csv(args.schedule, SCHEDULE_FIELDS, schedule)

    counts = Counter(int(g["year"]) for g in scores)
    log.info("%d games in %s: %s", len(scores), args.output,
             ", ".join(f"{y}={n}" for y, n in sorted(counts.items())))
    if off_limits:
        log.warning("Seasons robots.txt puts off limits, not requested: %s",
                    ", ".join(map(str, off_limits)))
    if failed:
        log.error("Seasons not updated: %s", ", ".join(map(str, failed)))
    return 1 if failed or (off_limits and args.years) else 0


if __name__ == "__main__":
    sys.exit(main())
