import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from pathlib import Path

from live_inputs import injury_override, penalty, player_rates
from ppp import market_log
from slate_report import suggested_parlays, top_picks


class InjuryTests(unittest.TestCase):
    def test_tiers_and_doubtful(self):
        self.assertEqual([penalty(x, "Out") for x in (13.99, 14, 19.99, 20)], [0, .5, .5, 1])
        self.assertEqual(penalty(20, "Doubtful"), .5)

    def test_recent_missed_and_team_cap(self):
        comp = {"competitors": [
            {"homeAway": "home", "team": {"id": "1", "abbreviation": "AAA"}},
            {"homeAway": "away", "team": {"id": "2", "abbreviation": "BBB"}},
        ]}
        injuries = [{"athlete": {"id": str(i), "displayName": f"Player {i}"}, "status": "Out"}
                    for i in range(1, 6)]
        payload = {"injuries": [{"team": {"id": "1"}, "injuries": injuries}]}
        rates = {str(i): (22, 30, 20) for i in range(1, 6)}
        history = {"AAA": [(set(), set())] * 4 + [({"1", "2", "3", "4", "5"}, set())] * 3}
        result = injury_override(payload, comp, rates, history, datetime.now(timezone.utc), "1", 1)
        self.assertEqual(float(result["home_points_adj"]), 0)
        history["AAA"][0] = None
        result = injury_override(payload, comp, rates, history, datetime.now(timezone.utc), "1", 1)
        self.assertEqual(float(result["home_points_adj"]), -2.5)
        self.assertIn("1 unknown", result["injury_source"])
        self.assertIn("team deduction capped", result["injury_source"])

    def test_missing_boxes_do_not_count_as_missed(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "boxes").mkdir()
            games = []
            for index in range(1, 9):
                games.append({"game_id": str(index), "tip_utc": f"2026-12-{index:02}T00:00:00Z",
                              "home_points": "100", "home": "AAA", "away": "BBB"})
                if index == 8:
                    continue
                players = [{"athlete": {"id": "2"}, "stats": ["30", "10"]}]
                if index <= 4:
                    players.append({"athlete": {"id": "1"}, "stats": ["30", "20"]})
                box = {"team": {"abbreviation": "AAA"}, "statistics": [
                    {"keys": ["minutes", "points"], "athletes": players}]}
                payload = {"plays": [{"text": "End of Game", "wallclock": f"2026-12-{index:02}T03:00:00Z"}],
                           "boxscore": {"players": [box]}}
                (cache / "boxes" / f"{index}.json").write_text(json.dumps(payload))
            rates, recent = player_rates(games, cache, date(2026, 12, 10),
                                         datetime(2026, 12, 10, tzinfo=timezone.utc))
            self.assertEqual(rates["1"], (20, 30, 4))
            self.assertEqual(len(recent["AAA"]), 7)
            self.assertIsNone(recent["AAA"][-1])
            self.assertEqual(sum("1" not in p and "1" not in u for item in recent["AAA"]
                                 if item is not None for p, u in [item]), 3)


class UnderGuardrailTests(unittest.TestCase):
    def status(self, forecast, line=230, opening=230):
        game = {"dk_pregame_current": line, "dk_pregame_open": opening}
        base = {"actual_total": None, "archived_book": None}
        return market_log(game, base, forecast, {"four_factors": [], "open_anchored": []}, {})["under_guardrail_status"]

    def test_strict_boundary_and_missing_line(self):
        self.assertEqual(self.status(224), "PASS")
        self.assertEqual(self.status(223.999), "BLOCKED")
        self.assertEqual(self.status(225, line=None), "UNAVAILABLE")
        self.assertEqual(self.status(225, opening=229), "BLOCKED")
        self.assertEqual(self.status(223, opening=None), "BLOCKED")

    def test_divergence_blocks_paper_qualification(self):
        errors = {"four_factors": [-10, 10] * 20, "open_anchored": [-10, 10] * 20}
        base = {"actual_total": None, "archived_book": None}
        game = {"dk_pregame_current": 230, "dk_pregame_open": 230}
        blocked = market_log(game, base, 223, errors, {})
        passing = market_log(game, base, 224, errors, {})
        self.assertFalse(blocked["under_paper_qualifies"])
        self.assertTrue(passing["under_paper_qualifies"])

    def test_only_over_picks_and_two_leg_parlays(self):
        rows = [
            {"game_id": str(i), "away": "GS", "home": "MEM", "fd_over_rating": "PLAY",
             "fd_over_probability": .7, "fd_over_target": 220,
             "fd_under_rating": "PLAY", "fd_under_probability": .9, "fd_under_target": 230}
            for i in range(4)
        ]
        picks = top_picks(rows)
        self.assertEqual(len(picks), 4)
        picks.append(("5", "other", "under", "PLAY", 230, .99))
        tickets = suggested_parlays(picks)
        self.assertEqual(len(tickets), 2)
        self.assertTrue(all(len(legs) == 2 and all(leg[2] == "over" for leg in legs) for _, legs in tickets))


class FatigueTests(unittest.TestCase):
    def test_rest_penalties_and_bump(self):
        from model import fatigue, rest_tag
        self.assertEqual(fatigue(0, 3), (-3.0, 0.0))
        self.assertEqual(fatigue(2, 0), (0.0, -2.0))
        self.assertEqual(fatigue(0, 0), (-3.0, -2.0))
        self.assertEqual(fatigue(2, 5), (.5, .5))
        self.assertEqual(fatigue(1, 4), (0.0, 0.0))
        self.assertEqual(fatigue(None, 3), (0.0, 0.0))
        self.assertEqual([rest_tag(0, True), rest_tag(0, False), rest_tag(1, True), rest_tag(3, False)],
                         ["Road B2B", "B2B", "1d", "2d+"])

    def test_heavy_starters_add_fatigue_only_on_b2b(self):
        from model import fatigue
        self.assertEqual(fatigue(0, 2, away_heavy=2), (-4.5, 0.0))
        self.assertEqual(fatigue(0, 2, away_heavy=1), (-3.0, 0.0))
        self.assertEqual(fatigue(2, 0, home_heavy=3), (0.0, -3.5))

    def test_heavy_starters_from_prior_day_box(self):
        from live_inputs import heavy_starters
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            (cache / "boxes").mkdir()

            def athlete(minutes, starter):
                return {"starter": starter, "stats": [minutes]}

            box = {"boxscore": {"players": [{"team": {"abbreviation": "AAA"}, "statistics": [{
                "keys": ["minutes"],
                "athletes": [athlete("37", True), athlete("36:00", True), athlete("30", True),
                             athlete("40", False)]}]}]}}
            (cache / "boxes" / "1.json").write_text(json.dumps(box))
            games = [
                {"game_id": "1", "tip_utc": "2026-12-20T23:00Z", "away": "AAA", "home": "BBB"},
                {"game_id": "2", "tip_utc": "2026-12-21T23:00Z", "away": "CCC", "home": "AAA"},
                {"game_id": "3", "tip_utc": "2026-12-23T23:00Z", "away": "AAA", "home": "CCC"},
            ]
            self.assertEqual(heavy_starters(games, cache), {("2", "home"): 2})


if __name__ == "__main__":
    unittest.main()
