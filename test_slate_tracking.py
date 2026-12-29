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

    def test_downward_steam_moves_projection_without_veto(self):
        from model import read_csv
        game = dict(read_csv("ppp_games.csv")[0])
        game.update(away_points="", home_points="", report_fd_total=200,
                    fd_api_alt_over_line=197, fd_api_alt_over_price=100, fd_tracked_open=200)
        first = evaluate([game], [], {}, date(2026, 12, 7))[0]
        game["fd_tracked_open"] = 202
        moved = evaluate([game], [], {}, date(2026, 12, 7))[0]
        self.assertAlmostEqual(first["four_factors"] - moved["four_factors"], .7, places=2)
        self.assertEqual(moved["fd_over_rating"], "TOP PRIORITY")
        self.assertGreater(moved["fd_over_edge"], 4.5)
        self.assertEqual(moved["fd_over_block_code"], "")
        self.assertAlmostEqual(market_projection(230, 225, 228), .75 * 230 + .25 * 225 - 1.05)

    def test_horizons_and_score_clamps(self):
        import math
        values = [(float(n),) for n in range(1, 13)]
        prior = 5.
        season = (sum(range(1, 13)) + 6 * prior) / 18
        weights = [.5 ** (lag / 3) for lag in range(10)]
        ewma = (sum(w * n for w, n in zip(weights, range(12, 2, -1))) + 2 * prior) / (sum(weights) + 2)
        recent = (sum(range(8, 13)) + 2 * prior) / 7
        self.assertTrue(math.isclose(shrunk_profile(values, (prior,))[0],
                                     .45 * season + .35 * ewma + .20 * recent))
        for away, home in ((-100, -100), (1000, 1000), (-100, 1000), (110, 117)):
            away, home = clamp_scores(away, home)
            self.assertTrue(85 <= away <= 145 and 85 <= home <= 145)
            self.assertTrue(175 <= away + home <= 275)

    def test_grade_thresholds_are_probability_edges(self):
        from slate_report import rating
        self.assertEqual(rating(.57, None, "PASS", edge=4.5), "TOP PRIORITY")
        self.assertEqual(rating(.569, None, "PASS", edge=4.5), "PASS")
        self.assertEqual(rating(.545, None, "PASS", edge=3.0), "STRONG LEAN")
        self.assertEqual(rating(.544, None, "PASS", edge=3.0), "PASS")
        self.assertEqual(rating(.9, None, "PASS", edge=None), "PASS")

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
            self.assertEqual(text.count("Warriors @ Knicks"), 2)
            self.assertNotIn("Warriors @ Celtics", text)
            self.assertGreater(text.index("Lakers @ Celtics"), text.index("Upcoming NBA Slate"))
            self.assertTrue(all(line.count("|") == 13 for line in text.splitlines()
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
            self.assertEqual(path.read_text().count("No pre-tip snapshot"), 2)

    def test_under_qualified_and_separate_probabilities(self):
        from slate_tracking import decisions
        from slate_report import rating
        row = self.row()
        row.update(fd_under_target=232, fd_under_rating=rating(.64, .54, "PASS", edge=5, under=True),
                   fd_under_probability=.64, fd_under_blend=.54, fd_under_win_probability=.64,
                   fd_under_edge=5)
        under = next(r for r in decisions([row], date(2026, 12, 10)) if r["market"] == "Under")
        self.assertEqual((under["tier"], under["decision"]), ("TOP PRIORITY", "PLAY"))
        self.assertEqual((under["four_factors_probability"], under["market_blend_probability"]), (.64, .54))
        self.assertIn("+5.0 pp edge", under["reason"])
        self.assertEqual(rating(.64, .54, "BLOCKED", edge=5, under=True), "TOP PRIORITY")
        self.assertEqual(rating(.64, .54, "PASS", edge=4.49, under=True), "STRONG LEAN")
        self.assertEqual(rating(.64, .54, "PASS", edge=2.99, under=True), "PASS")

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

    def test_compact_reason_names_rotation_and_counts_bench(self):
        source = ("Injury Rates Incomplete; home Scottie Barnes: Out, 35.0 MPG, PTS/36 28.9, estimated DRtg 110.8; "
                  "home Trayce Jackson-Davis: Out, 8.7 MPG; edge -12.5 pts; home B2B fatigue")
        reason = compact_reason({"reason": source, "home": "TOR", "away": "NOP", "edge": -12.5})
        self.assertIn("OUT: Scottie Barnes (+1 bench out)", reason)
        self.assertIn("-12.5 pp edge", reason)
        self.assertIn("B2B fatigue: Home", reason)
        self.assertNotIn("PTS/36", reason)
        self.assertNotIn("DRtg", reason)
        self.assertNotIn("Injury Rates Incomplete", reason)
        self.assertLessEqual(len(reason), 176)


if __name__ == "__main__":
    unittest.main()
