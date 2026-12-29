import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from live_inputs import injury_override, parse_team_statistics, player_rates
from model import bounded_scores, read_csv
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
        self.assertAlmostEqual(result["home_defense_adj_per100"], 1.5)
        self.assertEqual(result["home_creator_status"], "Out")
        self.assertEqual(result["injury_auto_status"], "ESPN_REVIEWED")
        self.assertLess(self.calculate(defensive_points=90)["home_defense_adj_per100"], 0)
        self.payload["injuries"][0]["injuries"][0]["status"] = "Doubtful"
        self.assertEqual(self.calculate()["home_defense_adj_per100"], 1.5)

    def test_incomplete_or_unavailable_rotation_does_not_infer_offset(self):
        self.assertEqual(self.calculate(count=1)["home_replacement_status"], "Unavailable")
        self.recent["AAA"].append(None)
        self.assertEqual(self.calculate()["home_replacement_status"], "Unavailable")

    def test_below_rotation_threshold_does_not_adjust(self):
        self.rates["out"] = (20, 23.9, 10)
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
        self.assertAlmostEqual(result["home_defense_collapse_points"], 1.5)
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

    def test_cached_pace_is_possession_weighted_average(self):
        entries = {("AAA", str(i)): [18, 36, 20, 100, 30, 100, 110, 100, 0, 0, 10500]
                   for i in range(3)}
        entries["AAA", "out"] = [24, 36, 40, 100, 30, 100, 100, 100, 0, 0, 10000]
        result = injury_override(self.payload, self.comp, self.rates, self.recent,
                                 self.capture, "1", 1, entries)
        self.assertAlmostEqual(result["home_pace_adjustment"], 5 * 30 / 48)


class ContextTests(unittest.TestCase):
    def test_extreme_replacement_inputs_cannot_escape_score_bounds(self):
        stats = parse_team_statistics({"athletes": [
            {"athlete": {"id": "starter"}, "stats": [
                {"name": "totalPoints", "value": 1800},
                {"name": "totalMinutes", "value": 2400},
                {"name": "gamesPlayed", "value": 80},
                {"name": "pace", "value": 150000}]},
            *[{"athlete": {"id": str(i)}, "stats": [
                {"name": "totalPoints", "value": 1600},
                {"name": "totalMinutes", "value": 1600},
                {"name": "gamesPlayed", "value": 80}]} for i in range(3)],
        ]})
        self.assertEqual(stats["players"]["starter"]["pts36"], 27)
        self.assertEqual(stats["players"]["starter"]["pace"], 120)
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        target = games[-1]
        comp = {"competitors": [
            {"homeAway": "home", "team": {"id": "1", "abbreviation": target["home"]}},
            {"homeAway": "away", "team": {"id": "2", "abbreviation": target["away"]}},
        ]}
        injury = injury_override(
            {"injuries": [{"team": {"id": "1"}, "injuries": [
                {"athlete": {"id": "starter", "displayName": "Starter"}, "status": "Out"}]}]},
            comp, {}, {}, datetime(2026, 1, 1, tzinfo=timezone.utc), target["game_id"], 1,
            team_statistics={"1": stats})
        parsed_row = next(r for r in evaluate(games, boxes, {target["game_id"]: injury}, date(2026, 12, 7))
                          if r["game_id"] == target["game_id"])
        self.assertEqual(injury["home_replacement_status"], "Applied")
        for side in ("away", "home"):
            self.assertTrue(85 <= parsed_row[f"four_factors_{side}"] <= 145)
        for value in (1e6, -1e6):
            override = {"injury_review": "Adjusted", "injury_source": "test",
                        "injury_review_utc": "2026-01-01T00:00Z", "slate_order": "1",
                        "away_points_adj": value, "home_points_adj": value,
                        "away_defense_collapse_points": value, "home_defense_collapse_points": value,
                        "away_pace_adjustment": value}
            row = next(r for r in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                       if r["game_id"] == target["game_id"])
            for prefix in ("v1", "baseline", "four_factors", "ensemble"):
                for side in ("away", "home"):
                    score = row[f"{prefix}_{side}"]
                    if score > 150:
                        raise ValueError(f"{prefix} {side} projection exceeds 150: {score}")
                    self.assertTrue(85 <= score <= 145, (prefix, side, score))
                self.assertTrue(175 <= row[prefix] <= 275)
            self.assertLessEqual(abs(row["away_injury_adjustment"]), 12)
            self.assertLessEqual(abs(row["home_injury_adjustment"]), 12)
        self.assertEqual(bounded_scores(85, 85), (87.5, 87.5))
        self.assertEqual(bounded_scores(145, 145), (137.5, 137.5))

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
        self.assertEqual(early["fd_over_block_code"], "INSUFFICIENT_BOXES")
        self.assertEqual(early["fd_over_rating"], "PASS")

    def test_defense_adjustment_increases_opponent_forecast(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        original = evaluate(games, boxes, {}, date(2026, 12, 7))
        target = next(row for row in original if row["late_game_script"] == "neutral")
        override = {"injury_review": "Adjusted", "injury_source": "test", "injury_review_utc": "2026-01-01T00:00Z",
                    "slate_order": "1", "home_defense_adj_per100": 2}
        changed = next(row for row in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                       if row["game_id"] == target["game_id"])
        self.assertAlmostEqual(changed["four_factors_away"] - target["four_factors_away"],
                               2 * target["pace"] / 100, places=2)

    def test_blowout_blocks_evaluated_over(self):
        games, boxes = read_csv("ppp_games.csv"), read_csv("ppp_boxes.csv")
        target = games[-1]
        target.update(home_spread=14.5, report_fd_total=220, dk_pregame_current=220,
                      dk_pregame_open=220)
        override = {"injury_review": "Clear", "injury_source": "test",
                    "injury_review_utc": "2026-01-01T00:00Z", "slate_order": "1",
                    "home_creator_status": "Out"}
        row = next(r for r in evaluate(games, boxes, {target["game_id"]: override}, date(2026, 12, 7))
                   if r["game_id"] == target["game_id"])
        self.assertEqual(row["fd_over_block_code"], "BLOCKED_BLOWOUT_PACE")
        self.assertEqual(row["fd_over_rating"], "PASS")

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
            self.assertIn("## Table 1: Over Totals", text)
            self.assertIn("## Table 2: Under Totals", text)
            self.assertIn("| Edge | Four Factors % | Market Blend % | Win % | Decision | Reason |", text)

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
