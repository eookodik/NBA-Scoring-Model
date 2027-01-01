import csv
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from ppp import clamp_scores, evaluate, market_projection, over_guardrail, shrunk_profile
from slate_tracking import compact_reason, update
from slate_report import write_slate

ET = ZoneInfo("America/New_York")


class SlateTrackingTests(unittest.TestCase):
    def row(self):
        return dict(game_id="1", forecast_date_et="2026-12-10", tip_et="2026-12-10T19:00:00-05:00",
                    away="GS", home="NY", fd_total=220, four_factors=225,
                    four_factors_away=112, four_factors_home=113,
                    fd_over_target=217, fd_under_target=223,
                    fd_over_rating="PLAY", fd_under_rating="PASS",
                    fd_over_probability=.65, fd_under_probability=.4,
                    fd_over_win_probability=.65, fd_under_win_probability=.4,
                    fd_over_edge=5.0, fd_under_edge=-3.0,
                    guardrail_status="PASS", under_guardrail_status="PASS")

    def test_freeze_grade_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            now = datetime(2026, 12, 10, 18, tzinfo=ET)
            history = update([self.row()], date(2026, 12, 10), path, now=now, fetch=lambda _: {}, legacy_path=path / "missing")
            self.assertEqual(len(history), 2)
            self.assertEqual(len(json.loads((path / "daily_slate.json").read_text())), 2)
            changed = self.row()
            changed["fd_over_rating"] = "PASS"
            history = update([changed], date(2026, 12, 10), path,
                             now=datetime(2026, 12, 11, 12, tzinfo=ET),
                             fetch=lambda _: {"Warriors @ Knicks": (110, 108, "1")}, legacy_path=path / "missing")
            over = next(r for r in history if r["market"] == "Over")
            self.assertEqual((over["decision"], over["result"]), ("PLAY", "WIN"))
            under = next(r for r in history if r["market"] == "Under")
            self.assertEqual(under["result"], "WIN")
            history = update([changed], date(2026, 12, 10), path,
                             now=datetime(2026, 12, 12, 12, tzinfo=ET),
                             fetch=lambda _: self.fail("Settled games must not be fetched again"), legacy_path=path / "missing")
            report = path / "README.md"
            write_slate(report, [changed], date(2026, 12, 10), generated=now, history=history)
            self.assertIn("| PLAY decisions | 1–0 | 100.0% |", report.read_text())
            self.assertIn("| PASS decisions | 1–0 | 100.0% |", report.read_text())
            with (path / "history_log.csv").open() as f:
                self.assertEqual(len(list(csv.DictReader(f))), 2)

    def test_guards_at_boundaries(self):
        def guard(opening, current, forecast, away=110, home=110, pace=100, away_top=False):
            return over_guardrail(opening, current, current - 3, forecast, away, home, pace, away_top)
        self.assertEqual(guard(230, 228.5, 228.99)[1], "")
        self.assertEqual(guard(230, 228.5, 229)[0], "PASS")
        self.assertFalse(guard(230, 228.5, 229.5)[2])
        self.assertFalse(guard(230, 228.6, 225)[2])
        self.assertEqual(guard(230, 230, 230, 105.9, 124, 102)[1], "")
        self.assertEqual(guard(230, 230, 230, 122, 102, 102, True)[0], "PASS")

    def test_downward_steam_reduces_score_without_moving_projection(self):
        from model import read_csv
        game = dict(read_csv("ppp_games.csv")[0])
        game.update(away_points="", home_points="", report_fd_total=200,
                    fd_api_alt_over_line=197, fd_api_alt_over_price=100, fd_tracked_open=200)
        first = evaluate([game], [], {}, date(2026, 12, 7))[0]
        game["fd_tracked_open"] = 202
        moved = evaluate([game], [], {}, date(2026, 12, 7))[0]
        self.assertEqual(first["four_factors"], moved["four_factors"])
        self.assertLess(moved["fd_over_composite"], first["fd_over_composite"])
        self.assertIn(moved["fd_over_rating"], {"TOP PRIORITY", "STRONG LEAN", "LEAN"})
        self.assertEqual(moved["fd_over_block_code"], "")
        self.assertAlmostEqual(market_projection(230, 225, 228), .75 * 225 + .25 * 230)

    def test_horizons_and_score_clamps(self):
        import math
        values = [(float(n),) for n in range(1, 13)]
        prior = 5.
        season = (sum(range(1, 13)) + 6 * prior) / 18
        weights = [.5 ** (lag / 3) for lag in range(7)]
        ewma = (sum(w * n for w, n in zip(weights, range(12, 5, -1))) + 2 * prior) / (sum(weights) + 2)
        self.assertTrue(math.isclose(shrunk_profile(values, (prior,))[0],
                                     .60 * season + .40 * ewma))
        for away, home in ((-100, -100), (1000, 1000), (-100, 1000), (110, 117)):
            away, home = clamp_scores(away, home)
            self.assertTrue(85 <= away <= 145 and 85 <= home <= 145)
            self.assertTrue(175 <= away + home <= 275)

    def test_composite_tier_boundaries(self):
        from slate_report import rating
        for score, expected in ((75, "TOP PRIORITY"), (74.999, "STRONG LEAN"),
                                (65, "STRONG LEAN"), (64.999, "LEAN"),
                                (58, "LEAN"), (57.999, "PASS"), (None, "PASS")):
            self.assertEqual(rating(score), expected)

    def test_continuous_components_and_missing_priors(self):
        from ppp import scoring_spread
        from slate_report import composite_score, rating
        def score(move=0, price=-110, spread=12, side="over"):
            return composite_score(237, 220, .92, spread, 258, 230, 103, 100, move, price, side)
        self.assertLess(score(move=-2), score(move=-1))
        self.assertLess(score(price=-150), score(price=-120))
        confidence = lambda spread: composite_score(233, 227, .65, spread, 240, 230, 101, 100, 0, -110, "over")
        self.assertLess(confidence(20), confidence(12))
        self.assertEqual(rating(score(move=-3, price=-150)), "TOP PRIORITY")
        self.assertIsNotNone(score(move=None, price=None))
        self.assertEqual(scoring_spread([]), 12)
        self.assertGreater(scoring_spread([-30, 30]), 12)
        self.assertLess(score(move=2, side="under"), score(move=-2, side="under"))
        args = (233, 227, .65, 12, 240, 230, 101, 100, 0, -110, "over")
        self.assertLess(composite_score(*args, injury_uncertainty=1), composite_score(*args))

    def test_missing_price_does_not_veto_and_lean_is_play(self):
        from slate_tracking import decisions
        row = self.row()
        row.update(fd_over_rating="LEAN", fd_over_composite=60, fd_over_price=None)
        over = next(r for r in decisions([row], date(2026, 12, 10)) if r["market"] == "Over")
        self.assertEqual((over["decision"], over["tier"], over["composite_score"]), ("PLAY", "LEAN", 60))
        self.assertIn("price unavailable", over["reason"])

    def test_invalid_frozen_projection_is_not_graded(self):
        from slate_tracking import invalidate_bad_snapshot
        row = dict(away_proj="100000", home_proj="100000", total_proj="200000",
                   decision="PLAY", result="")
        invalidate_bad_snapshot(row)
        self.assertEqual((row["decision"], row["result"]), ("PASS", "INVALID_SNAPSHOT"))
        self.assertEqual(row["total_proj"], "")

    def test_report_and_export_keep_started_games_and_separate_future(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            today = self.row()
            future = dict(today, game_id="2", forecast_date_et="2026-12-11",
                          tip_et="2026-12-11T19:00:00-05:00", away="LAL", home="BOS")
            final = dict(today, game_id="3", away="GS", home="BOS", actual_total=220)
            rows = [future, final, today]
            day = date(2026, 12, 10)
            update(rows, day, path, now=datetime(2026, 12, 10, 18, tzinfo=ET),
                   fetch=lambda _: {}, legacy_path=path / "missing")
            changed = dict(today, four_factors=240, four_factors_home=128)
            history = update([future, final, changed], day, path,
                             now=datetime(2026, 12, 10, 20, tzinfo=ET),
                             fetch=lambda _: {}, legacy_path=path / "missing")
            exported = json.loads((path / "daily_slate.json").read_text())
            self.assertEqual(len(exported), 4)
            frozen = next(r for r in exported if r["game_id"] == "1" and r["market"] == "Over")
            self.assertEqual(float(frozen["total_proj"]), 225)
            report = path / "README.md"
            write_slate(report, [future, final, changed], day,
                        generated=datetime(2026, 12, 10, 20, tzinfo=ET), history=history)
            text = report.read_text()
            self.assertEqual(text.count("Warriors @ Knicks"), 1)
            self.assertNotIn("Warriors @ Celtics", text)
            self.assertGreater(text.index("Lakers @ Celtics"), text.index("Upcoming NBA Slate"))
            self.assertEqual(text.count("Lakers @ Celtics"), 1)
            self.assertNotIn("Under", text)
            self.assertTrue(all(line.count("|") == 11 for line in text.splitlines()
                                if " @ " in line and line.startswith("|")))

    def test_post_tip_missing_snapshot_is_logged_as_ungradable_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = self.row()
            history = update([row], date(2026, 12, 10), tmp,
                             now=datetime(2026, 12, 11, 12, tzinfo=ET),
                             fetch=lambda _: self.fail("No pre-tip line to grade"),
                             legacy_path=Path(tmp) / "missing")
            self.assertEqual(len(history), 2)
            self.assertTrue(all(r["decision"] == "PASS" and r["result"] == "NO_PRETIP_SNAPSHOT" for r in history))
            self.assertEqual(len(json.loads((Path(tmp) / "daily_slate.json").read_text())), 2)
            path = Path(tmp) / "README.md"
            write_slate(path, [row], date(2026, 12, 10), history=history)
            self.assertEqual(path.read_text().count("No pre-tip"), 1)

    def test_dashboard_renders_frozen_blended_probability_and_compact_reasons(self):
        row = self.row()
        row.update(fd_over_rating="STRONG LEAN", fd_over_composite=74.2,
                   fd_over_probability=.76, fd_over_blend=.62, fd_over_win_probability=.62,
                   fd_over_price=-142, model_total=230, pace=102, league_pace=100,
                   home_defense_collapse_points=2, away_injury_gross=-1, injury_source="ESPN")
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            write_slate(path, [row], date(2026, 12, 10),
                        generated=datetime(2026, 12, 10, 12, tzinfo=ET))
            line = next(line for line in path.read_text().splitlines() if "Warriors @ Knicks" in line)
            cells = [cell.strip() for cell in line.strip("|").split("|")]
            self.assertEqual(cells[2:9], ["225.0", "Over 217 / -142", "76.0%", "62.0%", "62.0%", "+5.0", "STRONG LEAN (74.2)"])
            self.assertLessEqual(len(cells[9].split()), 10)

    def test_under_qualified_and_separate_probabilities(self):
        from slate_tracking import decisions
        from slate_report import rating
        row = self.row()
        row.update(fd_under_target=232, fd_under_rating=rating(75),
                   fd_under_probability=.64, fd_under_blend=.54, fd_under_win_probability=.64,
                   fd_under_edge=5)
        under = next(r for r in decisions([row], date(2026, 12, 10)) if r["market"] == "Under")
        self.assertEqual((under["tier"], under["decision"]), ("TOP PRIORITY", "PLAY"))
        self.assertEqual((under["four_factors_probability"], under["market_blend_probability"]), (.64, .54))
        self.assertNotIn("+5.0", under["reason"])

    def test_legacy_backfill_is_idempotent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            source = path / "legacy.csv"
            source.write_text("date,matchup,tip_et,espn_event_id,over_tier,over_target,over_result,under_tier,under_target,under_result,away_score,home_score\n"
                              "2026-12-09,Warriors @ Knicks,2026-12-09T19:00:00-05:00,42,LEAN,219.5,LOSS,PLAY,225.5,WIN,110,108\n")
            for _ in range(2):
                history = update([], date(2026, 12, 10), path, now=datetime(2026, 12, 10, 12, tzinfo=ET),
                                 fetch=lambda _: self.fail("Already settled"), legacy_path=source)
            self.assertEqual(len(history), 2)
            self.assertEqual({(r["market"], r["decision"], r["result"]) for r in history},
                             {("Over", "PASS", "LOSS"), ("Under", "PLAY", "WIN")})

    def test_compact_reason_shows_drivers_and_drags(self):
        reason = compact_reason(dict(model_total=235, fd_total=225, pace=102, league_pace=100,
                                     home_defense_collapse_points=2, market_move=-1,
                                     fd_over_price=-145, injury_source="ESPN"), side="over")
        self.assertIn("fast pace", reason)
        self.assertIn("def out", reason)
        self.assertIn("line steam down", reason)
        self.assertIn("high vig", reason)
        self.assertNotIn("-145", reason)
        self.assertLessEqual(len(reason.split()), 10)

    def test_injury_reasons_render_player_fields_not_dicts(self):
        row = dict(home="DET", home_injury_gross=-2,
                   home_out_players=[{"name": "John Collins", "status": "Out", "mpg": 25.29}],
                   fd_over_price=-110)
        self.assertEqual(compact_reason(row, side="over"), "Pistons: John Collins Out")
        row.update(home_defense_collapse_points=2)
        self.assertEqual(compact_reason(row, side="over"), "Pistons: John Collins Out (def out)")
        row["home_out_players"] = ["John Collins"]
        self.assertEqual(compact_reason(row, side="over"), "Pistons: John Collins Out (def out)")
        row["home_out_players"] = [{"mpg": 25.29, "status": "Out"}]
        self.assertEqual(compact_reason(row, side="over"), "Pistons def out")

    def test_frozen_injury_reason_renders_cleanly_without_mutating_history(self):
        from slate_report import dashboard_reason
        reason = "slow pace; Pistons {'name': 'John Collins', 'mpg': 25.29, 'status': 'Out'}"
        row = self.row()
        from slate_tracking import decisions
        saved = decisions([row], date(2026, 12, 10))
        over = next(record for record in saved if record["market"] == "Over")
        over["reason"] = reason
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "README.md"
            write_slate(path, [row], date(2026, 12, 10), history=saved,
                        generated=datetime(2026, 12, 10, 12, tzinfo=ET))
            line = next(line for line in path.read_text().splitlines() if "Warriors @ Knicks" in line)
        self.assertIn("slow pace; Pistons: John Collins Out", line)
        self.assertNotIn("mpg", line)
        self.assertNotIn("{", line)
        self.assertEqual(line.count("|"), 11)
        self.assertEqual(over["reason"], reason)
        self.assertEqual(dashboard_reason({"reason": "Jazz {'name': 'Jaxson Hayes', 'mpg':"}),
                         "Jazz: injury details unavailable")

    def test_frozen_injury_reasons_are_cleaned_in_exports(self):
        row = self.row()
        day = date(2026, 12, 10)
        reason = "slow pace; Pistons {'name': 'John Collins', 'mpg': 25.29, 'status': 'Out'}"
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp)
            now = datetime(2026, 12, 10, 18, tzinfo=ET)
            update([row], day, path, now=now, fetch=lambda _: {}, legacy_path=path / "missing")
            history_path = path / "history_log.csv"
            with history_path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                fields, records = reader.fieldnames, list(reader)
            records[0]["reason"] = reason
            with history_path.open("w", newline="", encoding="utf-8") as handle:
                writer = csv.DictWriter(handle, fieldnames=fields, lineterminator="\n")
                writer.writeheader()
                writer.writerows(records)

            frozen = update([row], day, path, now=datetime(2026, 12, 10, 20, tzinfo=ET),
                            fetch=lambda _: {}, legacy_path=path / "missing")
            with history_path.open(newline="", encoding="utf-8") as handle:
                reader = csv.DictReader(handle)
                self.assertEqual(reader.fieldnames, fields)
                exported = list(reader)
            slate = json.loads((path / "daily_slate.json").read_text())
            expected = "slow pace; Pistons: John Collins Out"
            self.assertEqual(frozen[0]["reason"], reason)
            self.assertEqual(exported[0], dict(records[0], reason=expected))
            self.assertEqual(slate[0], dict(exported[0]))


if __name__ == "__main__":
    unittest.main()
