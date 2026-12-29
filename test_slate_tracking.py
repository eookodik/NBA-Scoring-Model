import csv
from datetime import date, datetime
import json
from pathlib import Path
import tempfile
import unittest
from zoneinfo import ZoneInfo

from ppp import over_guardrail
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
        self.assertEqual(guard(230, 228.5, 228.99)[1], "ANTI_STEAM")
        self.assertEqual(guard(230, 228.5, 229)[0], "PASS")
        self.assertTrue(guard(230, 228.5, 229.5)[2])
        self.assertFalse(guard(230, 228.6, 225)[2])
        self.assertEqual(guard(230, 230, 230, 105.9, 124, 102)[1], "TWO_SIDED_FLOOR")
        self.assertEqual(guard(230, 230, 230, 122, 102, 102, True)[0], "PASS")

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
                   fd_under_probability=.64, fd_under_blend=.54)
        under = next(r for r in decisions([row], date(2026, 12, 10)) if r["market"] == "Under")
        self.assertEqual((under["tier"], under["decision"]), ("TOP PRIORITY", "PLAY"))
        self.assertEqual((under["four_factors_probability"], under["market_blend_probability"]), (.64, .54))
        self.assertIn("+7.0 edge", under["reason"])
        self.assertEqual(rating(.64, .54, "BLOCKED", edge=5, under=True), "PASS")
        self.assertEqual(rating(.64, .54, "PASS", edge=4.99, under=True), "STRONG LEAN")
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
        self.assertIn("OUT: Scottie Barnes (+1 bench)", reason)
        self.assertIn("-12.5 edge", reason)
        self.assertIn("B2B fatigue: Home", reason)
        self.assertNotIn("PTS/36", reason)
        self.assertNotIn("DRtg", reason)
        self.assertNotIn("Injury Rates Incomplete", reason)
        self.assertLessEqual(len(reason), 176)

    def test_report_sanitizes_every_table_cell(self):
        with tempfile.TemporaryDirectory() as tmp:
            row = self.row()
            history = update([row], date(2026, 12, 10), tmp,
                             now=datetime(2026, 12, 10, 18, tzinfo=ET),
                             fetch=lambda _: {}, legacy_path=Path(tmp) / "missing")
            for record in history:
                record["matchup"] = "Warriors<br/>\\n\\n @ Knicks".replace("\\n", "\n")
                record["reason"] = "Starter out<BR>\\n\\nedge".replace("\\n", "\n")
            path = Path(tmp) / "README.md"
            write_slate(path, [row], date(2026, 12, 10), history=history)
            text = path.read_text()
            self.assertNotRegex(text, r"(?i)<\s*br\s*/?\s*>")
            rows = [line for line in text.splitlines() if "Warriors" in line]
            self.assertEqual(len(rows), 2)
            for line in rows:
                self.assertEqual(len(line.split("|")), 14)
                self.assertIn("Warriors @ Knicks", line)
                self.assertIn("Starter out edge", line)


if __name__ == "__main__":
    unittest.main()
