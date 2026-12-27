import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from live_inputs import injury_override, player_rates
from model import read_csv
from ppp import evaluate, late_game_adjustment, projected_score
from slate_report import write_slate


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.comp = {"competitors": [
            {"homeAway": "home", "team": {"id": "1", "abbreviation": "AAA"}},
            {"homeAway": "away", "team": {"id": "2", "abbreviation": "BBB"}},
        ]}
        self.payload = {"injuries": [{"team": {"id": "1"}, "injuries": [
            {"athlete": {"id": "out"}, "status": "Out"}]}]}
        self.rates = {"out": (22, 30, 10)} | {str(i): (15 - i, 30, 10) for i in range(6)}
        self.recent = {"AAA": [({"out"} | {str(i) for i in range(6)}, set())]}
        self.capture = datetime(2026, 12, 10, tzinfo=timezone.utc)

    def calculate(self, pts=16.5, threes=36, attempts=100, count=6):
        entries = {("AAA", str(i)): [pts, 36, 20, 100, threes, attempts] for i in range(count)}
        return injury_override(self.payload, self.comp, self.rates, self.recent,
                               self.capture, "1", 1, entries)

    def test_scoring_and_three_point_thresholds(self):
        self.assertEqual(self.calculate()["home_replacement_offset"], .5)
        self.assertEqual(self.calculate(pts=16.49, threes=37)["home_replacement_offset"], .5)
        below = self.calculate(pts=16.49, threes=36)
        self.assertEqual(below["home_replacement_offset"], 0)
        self.assertEqual(float(below["home_points_adj"]), -1)
        self.assertEqual(float(self.calculate()["home_points_adj"]), -.5)

    def test_incomplete_or_unavailable_rotation_does_not_infer_offset(self):
        self.assertEqual(self.calculate(count=5)["home_replacement_status"], "Unavailable")
        self.assertEqual(self.calculate(attempts=0)["home_replacement_status"], "Unavailable")
        self.recent["AAA"].append(None)
        self.assertEqual(self.calculate()["home_replacement_status"], "Unavailable")

    def test_usage_weighting_and_injured_player_exclusion(self):
        entries = {("AAA", str(i)): [15, 36, 10, 100, 30, 100] for i in range(6)}
        entries["AAA", "0"] = [20, 36, 50, 100, 30, 100]
        entries["AAA", "out"] = [40, 36, 90, 100, 90, 100]
        result = injury_override(self.payload, self.comp, self.rates, self.recent,
                                 self.capture, "1", 1, entries)
        self.assertEqual(result["home_replacement_offset"], .5)
        self.assertIn("PTS/36 17.50", result["home_replacement_detail"])

    def test_player_box_rates_and_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "boxes").mkdir()
            game = {"game_id": "1", "tip_utc": "2026-12-08T23:00Z", "home_points": "100",
                    "home": "AAA", "away": "BBB", "possessions": "100"}
            group = {"keys": ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted",
                              "freeThrowsMade-freeThrowsAttempted", "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
                              "turnovers"],
                     "athletes": [{"athlete": {"id": "1"}, "stats": ["36", "18", "6-15", "2-4", "4-10", "2"]}]}
            payload = {"plays": [{"text": "End of Game", "wallclock": "2026-12-09T02:00Z"}],
                       "boxscore": {"players": [{"team": {"abbreviation": "AAA"}, "statistics": [group]}]}}
            (cache / "boxes" / "1.json").write_text(json.dumps(payload))
            rates, _, entries = player_rates([game], cache, date(2026, 12, 10), self.capture, replacements=True)
            self.assertEqual(rates["1"], (18, 36, 1))
            self.assertAlmostEqual(entries["AAA", "1"][2], 18.76)
            self.assertEqual(entries["AAA", "1"][3:], [75, 4, 10])
            _, recent, entries = player_rates([game], cache, date(2026, 12, 10),
                                              datetime(2026, 12, 9, 1, tzinfo=timezone.utc), replacements=True)
            self.assertFalse(entries)
            self.assertEqual(recent["AAA"], [None])


class ContextTests(unittest.TestCase):
    def test_b2b_defense_and_offense_are_separate(self):
        profile = (.54, .13, .25, .24)
        args = (profile, profile, profile, .78, 1.12, 100)
        baseline = projected_score(*args, 0, 0, 0, 0)
        offense = projected_score(*args, 1, 0, 0, 0)
        defense = projected_score(*args, 0, 0, 0, 0, 1)
        both = projected_score(*args, 1, 0, 0, 0, 1)
        self.assertAlmostEqual(offense[0] - baseline[0], -.6)
        self.assertGreater(defense[3], 0)
        self.assertAlmostEqual(defense[0] - baseline[0], defense[3])
        self.assertAlmostEqual(both[0] - baseline[0], defense[3] - .6)
        self.assertEqual(defense[2][0], .545)
        self.assertEqual(defense[2][3], .25)

    def test_late_game_boundaries_and_no_overtime_amplification(self):
        self.assertAlmostEqual(late_game_adjustment(110, 115, 5), 1.375)
        self.assertEqual(late_game_adjustment(110, 115.01, 5), 0)
        self.assertAlmostEqual(late_game_adjustment(105, 115, 0), -2.2)

    def test_forecast_and_report_include_components(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        rows = evaluate(games, boxes, {}, date(2026, 12, 7))
        row = rows[-1]
        self.assertAlmostEqual(row["four_factors"], row["four_factors_away"] + row["four_factors_home"], places=2)
        self.assertIn("late_game_adjustment", row)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "slate.md"
            write_slate(path, [row], date.fromisoformat(row["forecast_date_et"]))
            text = path.read_text()
            self.assertIn("Replacement Scoring | B2B Split | Late-Game Pace", text)
            self.assertIn(f'{row["late_game_adjustment"]:+.3f} pts', text)
            self.assertIn("away unavailable", text)

    def test_net_replacement_enters_forecast(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        original = evaluate(games, boxes, {}, date(2026, 12, 7))
        target = next(row for row in original if row["late_game_script"] == "neutral")
        game = next(game for game in games if game["game_id"] == target["game_id"])
        common = {"injury_review": "Adjusted", "injury_source": "test", "injury_review_utc": "2026-01-01T00:00Z",
                  "slate_order": "1", "away_injury_gross": -1, "away_replacement_status": "Applied"}
        gross = dict(common, away_points_adj="-1", away_replacement_offset=0)
        net = dict(common, away_points_adj="-.5", away_replacement_offset=.5)
        without = next(row for row in evaluate(games, boxes, {game["game_id"]: gross}, date(2026, 12, 7))
                       if row["game_id"] == game["game_id"])
        with_offset = next(row for row in evaluate(games, boxes, {game["game_id"]: net}, date(2026, 12, 7))
                           if row["game_id"] == game["game_id"])
        self.assertAlmostEqual(with_offset["four_factors"] - without["four_factors"], .5, places=3)
        self.assertEqual(with_offset["away_replacement_offset"], .5)


if __name__ == "__main__":
    unittest.main()
