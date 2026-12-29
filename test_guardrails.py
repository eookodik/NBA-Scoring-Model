import json
import io
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from unittest.mock import patch

from collect import pregame_dk
from live_inputs import injury_override, load_live_inputs, parse_team_statistics, player_rates
from odds_api import OddsClient, home_spread
from ppp import evaluate, extract_boxes, market_log
from slate_report import suggested_parlays, top_picks


class InjuryTests(unittest.TestCase):
    def test_cumulative_rates_and_clamps(self):
        payload = {"athletes": [
            {"athlete": {"id": "1"}, "stats": [
                {"name": "gamesPlayed", "value": 10}, {"name": "minutes", "value": 300},
                {"name": "points", "value": 500}, {"name": "defensiveRating", "value": 90}]},
            {"athlete": {"id": "2"}, "stats": [
                {"name": "gamesPlayed", "value": 2}, {"name": "minutes", "value": 40},
                {"name": "points", "value": 1}, {"name": "defensiveRating", "value": 140}]},
            {"athlete": {"id": "3"}, "stats": [{"name": "gamesPlayed", "value": 0}]},
        ]}
        players = parse_team_statistics(payload)["players"]
        self.assertEqual((players["1"]["mpg"], players["1"]["pts36"], players["1"]["drtg"]), (30, 42, 98))
        self.assertEqual((players["2"]["mpg"], players["2"]["pts36"], players["2"]["drtg"]), (20, 5, 126))
        self.assertEqual((players["3"]["pts36"], players["3"]["drtg"]), (14, 113.5))

    def test_team_stats_normalize_players_and_rookie_defaults(self):
        payload = {"results": {"stats": {"categories": [
            {"name": "general", "stats": [
                {"name": "avgPoints", "value": 112.3},
                {"name": "defensiveRating", "value": 111.2},
                {"name": "pace", "value": 101.5},
            ]},
        ]}, "athletes": [
            {"athlete": {"id": "7"}, "stats": [
                {"name": "avgPoints", "value": 18.0}, {"name": "avgMinutes", "value": 27.0},
                {"name": "avgRebounds", "value": 5.0}, {"name": "avgSteals", "value": 1.2},
                {"name": "avgBlocks", "value": 0.4}, {"name": "defensiveRating", "value": 108.0},
                {"name": "pace", "value": 104.0},
            ]},
            {"athlete": {"id": "8"}, "stats": [{"name": "gamesPlayed", "value": 0}]},
        ]}}
        stats = parse_team_statistics(payload)
        self.assertEqual((stats["drtg"], stats["pace"]), (111.2, 101.5))
        self.assertEqual((stats["players"]["7"]["pts36"], stats["players"]["7"]["mpg"]), (24, 27))
        self.assertEqual(stats["players"]["7"]["drtg"], 108)
        self.assertEqual(stats["players"]["7"]["pace"], 104)
        self.assertEqual(stats["players"]["8"]["pts36"], 14)
        self.assertEqual(stats["players"]["8"]["drtg"], 113.5)

    def test_summary_injuries_fallback_when_league_feed_unavailable(self):
        now = datetime.now(timezone.utc)
        tip = now + timedelta(hours=2)
        day = tip.astimezone(__import__("model").ET).date()
        games = [dict(game_id="1", tip_utc=tip.isoformat(), home_points="", home="AAA", away="BBB")]
        comp = {"id": "1", "status": {"type": {"name": "STATUS_SCHEDULED"}},
                "competitors": [{"homeAway": "home", "team": {"id": "1", "abbreviation": "AAA"}},
                                {"homeAway": "away", "team": {"id": "2", "abbreviation": "BBB"}}]}
        summary = {"header": {"competitions": [comp]}, "injuries": [
            {"team": {"id": "1"}, "injuries": [
                {"athlete": {"id": "q", "displayName": "Starter"}, "status": "Questionable"}]}]}

        def fake_fetch(endpoint, path):
            return {"injuries": [{"team": {"id": "1"}}]} if endpoint == "injuries" else summary

        with patch("live_inputs.fetch", side_effect=fake_fetch), \
             patch("live_inputs.player_rates", return_value=({"q": (20, 30, 10)}, {}, {})):
            slate, _, _ = load_live_inputs(games, Path("."), day)
        self.assertIn("Starter: Questionable", slate["1"]["injury_source"])
        self.assertIn("/summary?event=1", slate["1"]["injury_source"])
        self.assertEqual(games[0]["injury_auto_status"], "ESPN_REVIEWED")

    def test_live_structured_feed_is_reused_and_questionable_is_flagged(self):
        now = datetime.now(timezone.utc)
        tip = now + timedelta(hours=2)
        day = tip.astimezone(__import__("model").ET).date()
        games = [dict(game_id="1", tip_utc=tip.isoformat(), home_points="", home="AAA", away="BBB")]
        comp = {"id": "1", "status": {"type": {"name": "STATUS_SCHEDULED"}},
                "competitors": [{"homeAway": "home", "team": {"id": "1", "abbreviation": "AAA"}},
                                {"homeAway": "away", "team": {"id": "2", "abbreviation": "BBB"}}]}
        feed = {"injuries": [{"team": {"id": "1"}, "injuries": [
            {"athlete": {"id": "q", "displayName": "Starter"}, "status": "Questionable"}]}]}

        def fake_fetch(endpoint, path):
            if endpoint == "injuries":
                return feed
            if endpoint.startswith("teams/"):
                return {"results": {"stats": {"categories": []}}}
            return {"header": {"competitions": [comp]}}

        with patch("live_inputs.fetch", side_effect=fake_fetch) as fetch, \
             patch("live_inputs.player_rates", return_value=({"q": (20, 30, 10)}, {}, {})):
            slate, _, _ = load_live_inputs(games, Path("."), day)
        self.assertEqual(fetch.call_args_list[0].args[0], "injuries")
        self.assertIn("teams/1/statistics", [call.args[0] for call in fetch.call_args_list])
        self.assertIn("Starter: Questionable", slate["1"]["injury_source"])
        self.assertIn("/nba/injuries", slate["1"]["injury_source"])

    def test_missing_replacement_data_does_not_block_injury_review(self):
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
        self.assertLess(float(result["home_points_adj"]), 0)
        self.assertEqual(result["injury_auto_status"], "ESPN_REVIEWED")
        self.assertEqual(result["home_replacement_status"], "Applied")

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
        self.assertEqual(self.status(223.999), "PASS")
        self.assertEqual(self.status(225, line=None), "UNAVAILABLE")
        self.assertEqual(self.status(225, opening=229), "PASS")
        self.assertEqual(self.status(223, opening=None), "PASS")

    def test_divergence_does_not_block_paper_qualification(self):
        errors = {"four_factors": [-10, 10] * 20, "open_anchored": [-10, 10] * 20}
        base = {"actual_total": None, "archived_book": None}
        game = {"dk_pregame_current": 230, "dk_pregame_open": 230}
        blocked = market_log(game, base, 223, errors, {})
        passing = market_log(game, base, 224, errors, {})
        self.assertTrue(blocked["under_paper_qualifies"])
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

    def test_signed_spread_requires_fresh_matched_sides(self):
        now = datetime(2026, 12, 10, 20, tzinfo=timezone.utc)
        game = {"away": "GS", "home": "NY"}
        market = {"key": "spreads", "last_update": now.isoformat(),
                  "outcomes": [{"name": "Golden State Warriors", "point": -14.5},
                               {"name": "New York Knicks", "point": 14.5}]}
        self.assertEqual(home_spread({"markets": [market]}, game, now), 14.5)
        market["last_update"] = (now - timedelta(minutes=26)).isoformat()
        self.assertIsNone(home_spread({"markets": [market]}, game, now))
        market["last_update"] = now.isoformat()
        market["outcomes"][1]["point"] = 15
        self.assertIsNone(home_spread({"markets": [market]}, game, now))

    def test_espn_spread_uses_explicit_home_favorite(self):
        comp = {"status": {"type": {"name": "STATUS_SCHEDULED"}}, "odds": [
            {"provider": {"name": "DraftKings"}, "spread": -14.5, "homeTeamOdds": {"favorite": False}}]}
        result = pregame_dk(comp, "2026-12-10T23:00:00Z", "2026-12-10T22:00:00+00:00")
        self.assertEqual(result["home_spread"], 14.5)
        comp["odds"][0]["homeTeamOdds"] = {}
        self.assertIsNone(pregame_dk(comp, "2026-12-10T23:00:00Z", "2026-12-10T22:00:00+00:00")["home_spread"])


class InputResilienceTests(unittest.TestCase):
    def test_every_odds_request_restricts_books(self):
        class Response(io.BytesIO):
            headers = {"x-requests-remaining": "50"}

        with patch("odds_api.urlopen", side_effect=lambda *args, **kwargs: Response(b"[]")) as call:
            client = OddsClient()
            client.key = "test-key"
            client.request("sports")
            client.request("sports/basketball_nba/odds", bookmakers="other", regions="eu")
            client.request("sports/basketball_nba/events/123/odds")
        for request in call.call_args_list:
            params = parse_qs(urlparse(request.args[0].full_url).query)
            self.assertEqual(params["bookmakers"], ["fanduel,draftkings"])
            self.assertEqual(params["regions"], ["us"])

    def test_missing_cached_boxes_do_not_stop_evaluation(self):
        from model import read_csv

        games = read_csv("ppp_games.csv")[:2]
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(extract_boxes(games, Path(tmp)), [])
        rows = evaluate(games, [], {}, date(2026, 12, 7))
        self.assertEqual([row["game_id"] for row in rows], [game["game_id"] for game in games])


class FatigueTests(unittest.TestCase):
    def test_rest_penalties_and_bump(self):
        from model import fatigue, rest_tag
        self.assertEqual(fatigue(0, 3), (-1.8, 0.0))
        self.assertEqual(fatigue(2, 0), (0.0, -.8))
        self.assertEqual(fatigue(0, 0), (-1.8, -.8))
        self.assertEqual(fatigue(2, 5), (0., 0.))
        self.assertEqual(fatigue(1, 4), (0.0, 0.0))
        self.assertEqual(fatigue(None, 3), (0.0, 0.0))
        self.assertEqual([rest_tag(0, True), rest_tag(0, False), rest_tag(1, True), rest_tag(3, False)],
                         ["Road B2B", "B2B", "1d", "2d+"])

    def test_heavy_starters_add_fatigue_only_on_b2b(self):
        from model import fatigue
        self.assertEqual(fatigue(0, 2, away_heavy=2), (-1.8, 0.0))
        self.assertEqual(fatigue(0, 2, away_heavy=1), (-1.8, 0.0))
        self.assertEqual(fatigue(2, 0, home_heavy=3), (0.0, -.8))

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
