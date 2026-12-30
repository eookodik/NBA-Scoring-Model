import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from live_inputs import injury_override, player_rates
from model import read_csv
from ppp import blowout_block, evaluate, late_game_adjustment, matchup_boost, projected_score
from slate_report import write_slate


class ReplacementTests(unittest.TestCase):
    def setUp(self):
        self.comp = {"competitors": [
            {"homeAway": "home", "team": {"id": "1", "abbreviation": "AAA"}},
            {"homeAway": "away", "team": {"id": "2", "abbreviation": "BBB"}},
        ]}
        self.payload = {"injuries": [{"team": {"id": "1"}, "injuries": [
            {"athlete": {"id": "out"}, "status": "Out"}]}]}
        self.rates = {"out": (20, 30, 10)} | {str(i): (10, 20, 10) for i in range(3)}
        self.recent = {"AAA": [({"out"} | {str(i) for i in range(3)}, set())]}
        self.capture = datetime(2026, 12, 10, tzinfo=timezone.utc)

    def calculate(self, defensive_points=120, count=3):
        entries = {("AAA", str(i)): [18, 36, 20, 100, 30, 100, defensive_points, 100]
                   for i in range(count)}
        entries["AAA", "out"] = [24, 36, 40, 100, 30, 100, 100, 100]
        return injury_override(self.payload, self.comp, self.rates, self.recent,
                               self.capture, "1", 1, entries)

    def test_scoring_redistribution_and_defensive_dropoff(self):
        result = self.calculate()
        self.assertAlmostEqual(result["home_injury_gross"], -20)
        self.assertAlmostEqual(result["home_replacement_offset"], 20)
        self.assertAlmostEqual(result["home_defense_collapse_points"], 2.5)
        self.assertEqual(result["home_creator_status"], "Out")
        self.assertEqual(result["injury_auto_status"], "ESPN_REVIEWED")
        self.assertEqual(self.calculate(defensive_points=90)["home_defense_collapse_points"], 0)
        self.payload["injuries"][0]["injuries"][0]["status"] = "Doubtful"
        doubtful = self.calculate()
        self.assertEqual(doubtful["home_defense_collapse_points"], 0)
        self.assertEqual(doubtful["home_doubtful_players"][0]["status"], "Doubtful")

    def test_missing_rotation_uses_default_replacement(self):
        self.assertEqual(self.calculate(count=1)["home_replacement_status"], "Applied")
        self.recent["AAA"].append(None)
        self.assertEqual(self.calculate()["home_replacement_status"], "Applied")

    def test_defender_must_be_verified_and_recently_active(self):
        self.recent["AAA"] = [(set(), set())] * 4 + [({"out"}, set())] * 3
        old = self.calculate()
        self.assertEqual(old["home_defense_collapse_points"], 0)
        self.assertEqual(float(old["home_points_adj"]), 0)
        self.recent["AAA"] = [(set(), set())] * 3 + [({"out"}, set())] * 4
        self.assertGreater(self.calculate()["home_defense_collapse_points"], 0)
        self.recent["AAA"] = [None] * 7
        self.assertEqual(self.calculate()["home_defense_collapse_points"], 0)
        self.recent["AAA"] = [({"out"}, set())]
        unverified = injury_override(self.payload, self.comp, self.rates, self.recent,
                                     self.capture, "1", 1)
        self.assertEqual(unverified["home_defense_collapse_points"], 0)

    def test_below_rotation_threshold_does_not_adjust(self):
        self.rates["out"] = (20, 21.9, 10)
        result = self.calculate()
        self.assertEqual(float(result["home_points_adj"]), 0)
        self.assertEqual(result["home_defense_adj_per100"], 0)

    def test_live_player_stats_drive_two_way_and_pace_adjustments(self):
        payload = {"injuries": [{"team": {"id": "1"}, "injuries": [
            {"athlete": {"id": "starter", "displayName": "Starter"}, "status": "Out"}]}]}
        rates = {"starter": (30, 30, 0), "r1": (10, 20, 0), "r2": (10, 20, 0)}
        history = {"AAA": [({"starter", "r1", "r2"}, set())]}
        stats = {"1": {"drtg": 110, "pace": 100, "players": {
            "starter": dict(pts36=36, mpg=30, drtg=105, rebounds=5, stocks=2, usage=25, pace=100),
            "r1": dict(pts36=18, mpg=20, drtg=125, rebounds=4, stocks=1, usage=10, pace=104),
            "r2": dict(pts36=18, mpg=20, drtg=125, rebounds=4, stocks=1, usage=10, pace=104),
        }}}
        result = injury_override(payload, self.comp, rates, history, self.capture, "1", 1,
                                 team_statistics=stats)
        self.assertEqual(result["injury_auto_status"], "ESPN_REVIEWED")
        self.assertAlmostEqual(float(result["home_points_adj"]), -7.5)
        self.assertAlmostEqual(result["home_defense_collapse_points"], 2.5)
        self.assertAlmostEqual(result["home_pace_adjustment"], 2.5)
        self.assertEqual(result["home_out_players"], [
            {"name": "Starter", "mpg": 30, "status": "Out"}])
        history["AAA"] = [(set(), set())]
        without_cached_roster = injury_override(
            payload, self.comp, rates, history, self.capture, "1", 1, team_statistics=stats)
        self.assertEqual(without_cached_roster["home_replacement_status"], "Applied")
        self.assertAlmostEqual(float(without_cached_roster["home_points_adj"]), -7.5)

    def test_player_box_rates_and_cutoff(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "boxes").mkdir()
            game = {"game_id": "1", "tip_utc": "2026-12-08T23:00Z", "home_points": "100", "away_points": "110",
                    "home": "AAA", "away": "BBB", "possessions": "100"}
            group = {"keys": ["minutes", "points", "fieldGoalsMade-fieldGoalsAttempted",
                              "freeThrowsMade-freeThrowsAttempted", "threePointFieldGoalsMade-threePointFieldGoalsAttempted",
                              "turnovers", "steals", "blocks"],
                     "athletes": [{"athlete": {"id": "1"}, "stats": ["36", "18", "6-15", "2-4", "4-10", "2", "2", "1"]}]}
            payload = {"plays": [{"text": "End of Game", "wallclock": "2026-12-09T02:00Z"}],
                       "boxscore": {"players": [{"team": {"abbreviation": "AAA"}, "statistics": [group]}]}}
            (cache / "boxes" / "1.json").write_text(json.dumps(payload))
            rates, _, entries = player_rates([game], cache, date(2026, 12, 10), self.capture, replacements=True)
            self.assertEqual(rates["1"], (18, 36, 1))
            self.assertAlmostEqual(entries["AAA", "1"][2], 18.76)
            self.assertEqual(entries["AAA", "1"][3:6], [75, 4, 10])
            self.assertAlmostEqual(entries["AAA", "1"][6], 110 * .75 - 3 + 3 * 36 / 240)
            self.assertEqual(entries["AAA", "1"][7], 75)
            _, recent, entries = player_rates([game], cache, date(2026, 12, 10),
                                              datetime(2026, 12, 9, 1, tzinfo=timezone.utc), replacements=True)
            self.assertFalse(entries)
            self.assertEqual(recent["AAA"], [None])


class ContextTests(unittest.TestCase):
    def test_matchup_boost_requires_active_creator(self):
        base = dict(away_top_offense=True, home_bottom_defense=True, home_top_offense=False,
                    away_bottom_defense=False, both_top_pace=False)
        self.assertEqual(matchup_boost(base, {"away_creator_status": "Active"}), (2.5, 0))
        for status in ("Out", "Doubtful", "Questionable", "Unknown"):
            self.assertEqual(matchup_boost(base, {"away_creator_status": status}), (0, 0))
        base["both_top_pace"] = True
        self.assertEqual(matchup_boost(base, {"away_creator_status": "Out"}), (1, 1))

    def test_blowout_requires_market_spread_and_out_underdog_creator(self):
        self.assertTrue(blowout_block(14.5, {"home_creator_status": "Out"}))
        self.assertTrue(blowout_block(-14.5, {"away_creator_status": "Out"}))
        self.assertFalse(blowout_block(14.49, {"home_creator_status": "Out"}))
        self.assertFalse(blowout_block(-14.5, {"home_creator_status": "Out"}))
        self.assertFalse(blowout_block(14.5, {"home_creator_status": "Doubtful"}))
        self.assertFalse(blowout_block(None, {"home_creator_status": "Out"}))

    def test_fallback_games_are_evaluated(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        rows = evaluate(games, boxes, {}, date(2026, 12, 7))
        self.assertEqual({row["game_id"] for row in rows}, {game["game_id"] for game in games})
        early = next(row for row in rows if row["forecast_variant"] == "Score fallback")
        self.assertEqual(early["fd_over_block_code"], "")
        self.assertEqual(early["fd_over_rating"], "PASS")

    def test_defense_adjustment_increases_opponent_forecast(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        original = evaluate(games, boxes, {}, date(2026, 12, 7))
        target = next(row for row in original if row["late_game_script"] == "neutral")
        override = {"injury_review": "Adjusted", "injury_source": "test", "injury_review_utc": "2026-01-01T00:00Z",
                    "slate_order": "1", "home_defense_collapse_points": 2,
                    "home_defense_collapse_verified": True}
        changed = next(row for row in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                       if row["game_id"] == target["game_id"])
        self.assertAlmostEqual(changed["four_factors_away"] - target["four_factors_away"], 2, places=2)
        override.pop("home_defense_collapse_verified")
        unverified = next(row for row in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                          if row["game_id"] == target["game_id"])
        self.assertEqual(unverified["four_factors_away"], target["four_factors_away"])
        self.assertEqual(unverified["home_defense_collapse_points"], 0)

    def test_blowout_does_not_block_evaluated_over(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        target = games[-1]
        target.update(home_spread=14.5, report_fd_total=220, dk_pregame_current=220,
                      dk_pregame_open=220)
        override = {"injury_review": "Clear", "injury_source": "test",
                    "injury_review_utc": "2026-01-01T00:00Z", "slate_order": "1",
                    "home_creator_status": "Out"}
        row = next(r for r in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                   if r["game_id"] == target["game_id"])
        self.assertEqual(row["fd_over_block_code"], "")
        self.assertIsNotNone(row["fd_over_composite"])

    def test_b2b_defense_and_offense_are_separate(self):
        from model import forecast
        game = dict(game_id="1", tip_utc="2026-12-10T23:00Z", away="AAA", home="BBB", neutral="0")
        def prior(day):
            return dict(date=date(2026, 12, day), scored=110, allowed=110,
                        pace=None, ortg=None, drtg=None)
        def prediction(away_day, home_day):
            return forecast(game, {"AAA": [prior(away_day)], "BBB": [prior(home_day)]},
                            (112, 112, 100, 1.2), {})
        baseline = prediction(7, 7)
        away = prediction(9, 7)
        home = prediction(7, 9)
        self.assertAlmostEqual(away["away_forecast"] - baseline["away_forecast"], -1.8)
        self.assertAlmostEqual(away["home_forecast"] - baseline["home_forecast"], 1.5)
        self.assertAlmostEqual(home["home_forecast"] - baseline["home_forecast"], -.8)
        self.assertAlmostEqual(home["away_forecast"] - baseline["away_forecast"], .8)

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
            self.assertIn("## Today's Over Totals", text)
            self.assertNotIn("## Today's Under Totals", text)
            self.assertIn("## Upcoming NBA Slate (Next 72 Hours)", text)
            self.assertIn("| Time | Matchup | Proj | Pick/Odds | FF% | Mkt% | Win% | Edge | Decision | Reason |", text)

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

    def test_market_anchor_and_scorer_injury_do_not_penalize_opponent(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        games[-1]["report_fd_total"] = 230
        original = evaluate(games, boxes, {}, date(2026, 12, 7))[-1]
        override = {"injury_review": "Adjusted", "injury_source": "test",
                    "injury_review_utc": "2026-01-01T00:00Z", "slate_order": "1",
                    "away_points_adj": "-4"}
        changed = evaluate(games, boxes, {games[-1]["game_id"]: override}, date(2026, 12, 7))[-1]
        self.assertAlmostEqual(changed["four_factors"], .75 * 230 + .25 * changed["model_total"], places=2)
        self.assertAlmostEqual(changed["four_factors_away"] - original["four_factors_away"], -1, places=2)
        self.assertAlmostEqual(changed["four_factors_home"], original["four_factors_home"], places=2)


if __name__ == "__main__":
    unittest.main()
