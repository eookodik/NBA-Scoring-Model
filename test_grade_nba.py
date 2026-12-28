import unittest
from datetime import date
from unittest.mock import patch

import grade_nba as grade


def report(stamp, rating="LEAN", target="213.5", tip="7:00 PM", under="PASS"):
    return f"""# NBA daily picks · 2026-12-16

Pre-tip refresh · Updated 2026-12-16 {stamp} ET

## Full slate

| Tip ET | Matchup | Market Total | Model Total | Over -3 % | Over Rating | Under +3 % | Under Rating |
|---|---|---|---|---|---|---|---|
| {tip} | Wizards @ Celtics | 216.5 | 218 | {target} · 55% / 53% | {rating} | 219.5 · 54% / 59% | {under} |
"""


class GradeTests(unittest.TestCase):
    def test_new_structured_report_is_not_parsed_as_legacy(self):
        self.assertEqual(grade.snapshots("# NBA daily picks · 2026-12-16\n\n## Table 1: Over Totals\n", "new"), [])

    def test_latest_decision_replaces_previous_including_pass(self):
        texts = {
            "a": report("10:00 AM", "PLAY"),
            "b": report("06:00 PM", "STRONG LEAN", "214.5"),
            "c": report("06:59 PM", "PASS"),
            "d": report("07:01 PM", "PLAY"),
        }

        def fake_git(*args):
            if args[0] == "rev-list":
                return "a\nb\nc\nd\n"
            return texts[args[1].split(":")[0]]

        with patch.object(grade, "git", side_effect=fake_git):
            decisions = grade.historical_decisions()
        self.assertEqual(len(decisions), 1)
        self.assertEqual(next(iter(decisions.values()))["over_tier"], "")
        self.assertEqual(grade.build_ledger(decisions, fetch=lambda day: self.fail(day)), [])

    def test_latest_tier_and_target(self):
        first = grade.snapshots(report("10:00 AM", "PLAY"), "a")[0]
        latest = grade.snapshots(report("06:00 PM", "LEAN", "214.5"), "b")[0]
        decisions = {(latest["date"], latest["matchup"]): latest}
        self.assertEqual(first["over_tier"], "PLAY")
        rows = grade.build_ledger(decisions, fetch=lambda _: {"Wizards @ Celtics": (100, 115, "42")},
                                  today=date(2026, 12, 17))
        self.assertEqual((rows[0]["over_tier"], rows[0]["over_target"], rows[0]["over_result"]),
                         ("LEAN", "214.5", "WIN"))

    def test_under_and_push_and_pending(self):
        row = grade.snapshots(report("06:00 PM", "PASS", under="STRONG LEAN (paper)"), "x")[0]
        self.assertEqual((row["under_tier"], row["under_target"]), ("STRONG LEAN", "219.5"))
        for score, expected in [((110, 109, "1"), "WIN"), ((110, 110, "1"), "LOSS")]:
            grade.grade(row, score)
            self.assertEqual(row["under_result"], expected)
        row["under_target"] = "220"
        grade.grade(row, (110, 110, "1"))
        self.assertEqual(row["under_result"], "PUSH")
        pending = grade.build_ledger({("2026-12-16", row["matchup"]): row},
                                     fetch=lambda _: {}, today=date(2026, 12, 17))
        self.assertEqual(pending[0]["under_result"], "PENDING")

    def test_both_sides_share_a_game_row(self):
        row = grade.snapshots(report("06:00 PM", "LEAN", under="LEAN (paper)"), "x")[0]
        rows = grade.build_ledger({(row["date"], row["matchup"]): row},
                                  fetch=lambda _: {"Wizards @ Celtics": (107, 108, "1")},
                                  today=date(2026, 12, 17))
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]["over_result"], rows[0]["under_result"]), ("WIN", "WIN"))

    def test_v2_boundary_and_fail_closed(self):
        old = report("06:45 PM").replace("2026-12-16", "2026-12-15")
        new = report("06:47 PM").replace("2026-12-16", "2026-12-15")
        self.assertEqual(grade.snapshots(old, "old")[0]["era"], "pre_v2")
        self.assertEqual(grade.snapshots(new, "new")[0]["era"], "v2_live")
        with self.assertRaises(ValueError):
            grade.snapshots(report("06:00 PM", "LEAN", "—"), "bad")

    def test_reporting_windows_push_and_season(self):
        def row(day, result, tier="PLAY", side="Over", era="v2_live"):
            data = dict(date=day, era=era, over_tier="", over_result="", under_tier="", under_result="")
            data[f"{side.lower()}_tier"] = tier
            data[f"{side.lower()}_result"] = result
            return data

        rows = [row("2026-12-16", "WIN"), row("2026-12-15", "PUSH", "LEAN", "Under"),
                row("2026-12-10", "LOSS", "STRONG LEAN", era="pre_v2"),
                row("2026-12-09", "WIN"), row("2026-12-17", "PENDING")]
        text = grade.render(rows, date(2026, 12, 17))
        week = text.split("## Last 7 Days (This Week)")[1].split("## Live Era")[0]
        self.assertIn("| All | 1–1–1 | 50.0% | 0 |", week)
        self.assertIn("| Under | 0–0–1 | — | 0 |", week)
        self.assertIn("| All | 2–1–1 | 66.7% | 1 |", text)

    def test_scoreboard_requires_final_and_matches_espn_aliases(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return b'{"events":[{"id":"7","competitions":[{"status":{"type":{"completed":true,"name":"STATUS_FINAL"}},"competitors":[{"homeAway":"away","team":{"abbreviation":"GSW"},"score":"101"},{"homeAway":"home","team":{"abbreviation":"NYK"},"score":"105"}]}]}]}'

        with patch.object(grade, "urlopen", return_value=Response()):
            self.assertEqual(grade.scoreboard("2026-12-16"), {"Warriors @ Knicks": (101, 105, "7")})


if __name__ == "__main__":
    unittest.main()
