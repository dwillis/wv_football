import csv
import unittest
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock

import requests

import scraper

PAGE = """<table><tr><td>menu</td></tr></table>
<table><tr><th>Date</th><th>Team</th><th>Score</th><th>Team</th><th>Score</th><th></th><th>Info</th></tr>
<tr><td>2024-08-30</td><td>Alpha **</td><td>21</td><td>Beta (OH)</td><td>14</td><td>2 OT</td><td>Rain</td></tr>
<tr><td>2024-08-30</td><td>Gamma (VA</td><td>0</td><td>Delta **</td><td>35</td><td></td></tr>
<tr><td>2024-11-29</td><td>Alpha</td><td>7</td><td>Delta</td><td>10</td><td></td></tr>
<tr><td>2024-12-07</td><td>Alpha **</td><td></td><td>Gamma (VA</td><td></td><td></td></tr>
</table>"""


class ParseTests(unittest.TestCase):
    def setUp(self):
        self.games = scraper.parse_schedule(PAGE, 2024)

    def test_home_team_scores_and_derived_columns(self):
        first, second, neutral, _ = self.games
        self.assertEqual((first["home_team"], first["visiting_team_state"]), ("Alpha", "OH"))
        self.assertEqual((first["winner"], first["total_points"]), ("Alpha", 35))
        self.assertEqual(first["notes"], "Info: Rain")
        self.assertEqual((first["overtimes"], second["overtimes"]), (2, 0))
        self.assertEqual((second["home_team"], second["home_team_score"]), ("Delta", 35))
        self.assertEqual(second["visiting_team_state"], "VA")
        self.assertEqual(neutral["home_team_known"], "no")

    def test_unplayed_game_is_kept_apart(self):
        self.assertEqual([scraper.is_final(g) for g in self.games], [True, True, True, False])

    def test_page_without_table_is_an_error(self):
        with self.assertRaises(scraper.ScrapeError):
            scraper.parse_schedule("<p>Down for maintenance</p>", 2024)

    def test_states(self):
        for team, state in {"Alpha": "WV", "A (A)": "PA", "B (CN)": "CN",
                            "C (VA": "VA", "St. Joe (Central)": "WV"}.items():
            self.assertEqual(scraper.state_from_team(team), state)


class MergeTests(unittest.TestCase):
    def game(self, home="Alpha", away="Beta", scores=(21, 14)):
        return scraper.add_derived({
            "year": 2024, "date": "2024-08-30", "home_team": home, "visiting_team": away,
            "home_team_score": scores[0], "visiting_team_score": scores[1]})

    def test_rerun_adds_nothing(self):
        games, added, changed = scraper.merge_games([self.game()], [self.game()])
        self.assertEqual((len(games), added, changed), (1, 0, 0))

    def test_corrected_score_swapped_sides_and_renamed_team_update_in_place(self):
        for new in (self.game(scores=(28, 14)), self.game("Beta", "Alpha", (14, 21)),
                    self.game(away="Beta Central")):
            games, added, changed = scraper.merge_games([self.game()], [new])
            self.assertEqual((games, added, changed), ([new], 0, 1))

    def test_renamed_school_uses_its_current_name(self):
        game = self.game(home="Chapmanville")
        self.assertEqual((game["home_team"], game["winner"]), ("Chapmanville Regional",) * 2)
        page = PAGE.replace("Alpha", "Chapmanville")
        names = {g["home_team"] for g in scraper.parse_schedule(page, 2024)}
        self.assertEqual(names, {"Chapmanville Regional", "Delta"})

    def test_games_missing_from_the_site_are_kept(self):
        games, added, _ = scraper.merge_games([self.game()], [self.game("Gamma", "Delta")])
        self.assertEqual((len(games), added), (2, 1))


ROBOTS = """User-agent: *
Disallow:
Crawl-delay: 60
Disallow: /hs/fb2019/
"""


class MainTests(unittest.TestCase):
    def run_main(self, folder, years, responses):
        """Run against canned (status, text) pages; return exit code and URLs requested."""
        urls = []

        def get(session, url, **kwargs):
            urls.append(url)
            name = "robots" if url.endswith("robots.txt") else url.split("/fb")[1][:4]
            response = requests.Response()
            response.status_code, text = responses[name]
            response._content = text.encode()
            return response

        with mock.patch.object(requests.Session, "get", get), \
                mock.patch.object(scraper.time, "sleep") as sleep:
            code = scraper.main(["--years", years, "--output", f"{folder}/scores.csv",
                                 "--schedule", f"{folder}/schedule.csv"])
        self.waits = [round(c.args[0]) for c in sleep.call_args_list]
        return code, [u.split(".com")[1][:10] for u in urls]

    def test_failed_season_keeps_data_and_exits_nonzero(self):
        pages = {"robots": (200, ROBOTS), "2024": (200, PAGE), "2025": (500, "")}
        with TemporaryDirectory() as folder:
            out = Path(folder, "scores.csv")
            self.assertEqual(self.run_main(folder, "2024-2025", pages)[0], 1)
            before = out.read_text()
            self.assertEqual(self.run_main(folder, "2024-2025", pages)[0], 1)
            self.assertEqual(out.read_text(), before)
            with open(out, newline="") as f:
                self.assertEqual(len(list(csv.DictReader(f))), 3)
            self.assertEqual(len(Path(folder, "schedule.csv").read_text().splitlines()), 2)

    def test_follows_robots_and_stops_when_refused(self):
        pages = {"robots": (200, ROBOTS), "2020": (200, PAGE), "2021": (469, "blocked")}
        with TemporaryDirectory() as folder:
            code, urls = self.run_main(folder, "2019-2022", pages)
        self.assertEqual(code, 1)
        self.assertEqual(urls, ["/robots.tx", "/hs/fb2020", "/hs/fb2021"])
        self.assertEqual(self.waits, [60, 60])

    def fetch_with(self, pages):
        """Fetch 2026 from {path: html}; anything else is a 404."""
        requested = []

        def get(site, path):
            requested.append(path)
            response = requests.Response()
            response.status_code = 200 if path in pages else 404
            response._content = pages.get(path, "").encode()
            return response

        pages["/robots.txt"] = ROBOTS
        with mock.patch.object(scraper.Site, "get", get):
            return scraper.Site().fetch_season(2026), requested[3:]

    def test_season_index_links_with_dates_need_one_request(self):
        whole = "/hs/fb2026/schedule.php?startdate=2026-07-01&enddate=2027-01-31"
        games, requested = self.fetch_with({
            "/hs/fb2026/showstandings.php":
                '<a href="./a.php">AA Standings</a>'
                '<a href=./schedule.php?startdate=2026-08-20&enddate=2026-08-26>Week 0</a>',
            whole: PAGE.replace("2024-", "2026-")})
        self.assertEqual((len(games), requested), (4, [whole]))

    def test_season_index_links_without_dates_are_each_read(self):
        folder = "/hs/fb2026/"
        games, requested = self.fetch_with({
            folder + "showstandings.php":
                '<a href="http://www.wvtailgatecentral.com/hs/fb2026/w.php?week=1">Week 1</a>'
                '<a href="w.php?week=2">Week 2</a><a href="p.php?r=1">Playoffs First Round</a>'
                '<a href="/hs/fb2025/w.php?week=1">Week 1</a>',
            folder + "w.php?week=1": PAGE.replace("2024-", "2026-"),
            folder + "p.php?r=1": PAGE.replace("2024-", "2026-").replace("Alpha", "Omega")})
        self.assertEqual(requested, [folder + p for p in
                                     ("w.php?week=1", "w.php?week=2", "p.php?r=1")])
        self.assertEqual(len(games), 7)

    def test_years(self):
        self.assertEqual(scraper.parse_years("2009-2011,2023"), [2009, 2010, 2011, 2023])
        self.assertEqual(scraper.current_season(date(2026, 1, 5)), 2025)


if __name__ == "__main__":
    unittest.main()
