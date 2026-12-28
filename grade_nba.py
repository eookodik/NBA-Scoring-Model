"""Rebuild the published NBA picks ledger and grade it against ESPN finals."""

import csv
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import io
import json
from pathlib import Path
import re
import subprocess
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from slate_report import TEAM_NAMES

ET = ZoneInfo("America/New_York")
ROOT = Path(__file__).resolve().parent
LEDGER = ROOT / "data/nba_settled_log.csv"
REPORT = ROOT / "results/NBA_PERFORMANCE.md"
API = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
V2_START = datetime.fromisoformat("2026-12-15T23:46:19+00:00")
TIERS = ("PLAY", "STRONG LEAN", "LEAN")
FIELDS = ("date", "matchup", "tip_et", "snapshot_et", "source_commit", "era",
          "over_tier", "over_target", "over_result", "under_tier", "under_target",
          "under_result", "away_score", "home_score", "actual_total", "espn_event_id")


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args], text=True)


def snapshots(text, commit):
    # New reports use the structured history ledger instead of parsing tables.
    if "## Full slate" not in text:
        return []
    heading = re.search(r"^# NBA daily picks · (\d{4}-\d\d-\d\d)$", text, re.M)
    updated = re.search(r"Updated (\d{4}-\d\d-\d\d \d{1,2}:\d\d [AP]M) ET", text)
    if not heading or not updated:
        return []
    day = date.fromisoformat(heading[1])
    stamp = datetime.strptime(updated[1], "%Y-%m-%d %I:%M %p").replace(tzinfo=ET)
    if stamp.date() != day:
        raise ValueError(f"{commit}: report timestamp does not match slate date")
    rows = []
    slate_rows = 0
    for line in text.splitlines():
        if not line.startswith("|"):
            continue
        cells = [part.strip() for part in line.strip("|").split("|")]
        if len(cells) < 8 or not re.fullmatch(r"\d{1,2}:\d\d [AP]M", cells[0]):
            continue
        if " @ " not in cells[1]:
            raise ValueError(f"{commit}: unrecognized matchup: {cells[1]}")
        slate_rows += 1
        tip_time = datetime.strptime(cells[0], "%I:%M %p").time()
        tip = datetime.combine(day, tip_time, ET)
        if stamp >= tip:
            continue
        choices = {}
        for side, target_cell, rating_cell in (("Over", cells[4], cells[5]), ("Under", cells[6], cells[7])):
            match = re.match(r"^(STRONG LEAN|PLAY|LEAN|PASS)\b", rating_cell)
            if not match:
                raise ValueError(f"{commit}: unrecognized rating: {rating_cell}")
            tier = match[1]
            if tier in TIERS:
                target = re.match(r"^(\d+(?:\.\d+)?)\s*·", target_cell)
                if not target:
                    raise ValueError(f"{commit}: missing target for {cells[1]} {side}")
                choices[side.lower()] = (tier, target[1])
        row = dict(date=day.isoformat(), matchup=cells[1], tip_et=tip.isoformat(),
                   snapshot_et=stamp.isoformat(), source_commit=commit,
                   era="v2_live" if stamp.astimezone(timezone.utc) >= V2_START else "pre_v2")
        for side in ("over", "under"):
            row[f"{side}_tier"], row[f"{side}_target"] = choices.get(side, ("", ""))
        rows.append(row)
    if "## Full slate" in text and not slate_rows and "No games in this slate" not in text:
        raise ValueError(f"{commit}: report has a slate but no pre-tip rows")
    return rows


def historical_decisions():
    latest = {}
    commits = git("rev-list", "--reverse", "HEAD", "--", "results/README.md").splitlines()
    if not commits:
        raise ValueError("No report history found; fetch the full git history before grading")
    for commit in commits:
        text = git("show", f"{commit}:results/README.md")
        for row in snapshots(text, commit):
            key = row["date"], row["matchup"]
            if key not in latest or row["snapshot_et"] >= latest[key]["snapshot_et"]:
                latest[key] = row
    return latest


def season_start(today):
    return today.year if today.month >= 7 else today.year - 1


def team_name(team):
    aliases = {"GSW": "GS", "NOP": "NO", "NYK": "NY", "PHX": "PHX",
               "SAS": "SA", "UTA": "UTAH", "WSH": "WSH"}
    code = aliases.get(team.get("abbreviation"), team.get("abbreviation"))
    name = TEAM_NAMES.get(code)
    if not name:
        raise ValueError(f"Unknown ESPN team: {team}")
    return name


def scoreboard(day):
    request = Request(f"{API}?dates={day.replace('-', '')}&limit=100",
                      headers={"User-Agent": "Mozilla/5.0"})
    with urlopen(request, timeout=30) as response:
        payload = json.load(response)
    if "events" not in payload:
        raise ValueError(f"ESPN scoreboard missing events for {day}")
    games = {}
    for event in payload["events"]:
        competition = event["competitions"][0]
        teams = {team["homeAway"]: team for team in competition["competitors"]}
        matchup = f'{team_name(teams["away"]["team"])} @ {team_name(teams["home"]["team"])}'
        if matchup in games:
            raise ValueError(f"Ambiguous ESPN matchup on {day}: {matchup}")
        status = competition["status"]["type"]
        if status["completed"] and status["name"] == "STATUS_FINAL":
            games[matchup] = (int(teams["away"]["score"]), int(teams["home"]["score"]), event["id"])
        else:
            games[matchup] = None
    return games


def grade(row, score):
    away, home, event_id = score
    actual = away + home
    row.update(away_score=str(away), home_score=str(home), actual_total=str(actual),
               espn_event_id=str(event_id))
    for side in ("over", "under"):
        if row[f"{side}_tier"]:
            target = Decimal(row[f"{side}_target"])
            row[f"{side}_result"] = "PUSH" if actual == target else (
                "WIN" if (actual > target) == (side == "over") else "LOSS")


def build_ledger(decisions, fetch=scoreboard, today=None):
    today = today or datetime.now(ET).date()
    rows = [dict(row) for row in decisions.values()
            if row["over_tier"] in TIERS or row["under_tier"] in TIERS]
    days = sorted({row["date"] for row in rows if date.fromisoformat(row["date"]) <= today})
    scores = {day: fetch(day) for day in days}
    for row in rows:
        row.update(away_score="", home_score="", actual_total="", espn_event_id="")
        for side in ("over", "under"):
            row[f"{side}_result"] = "PENDING" if row[f"{side}_tier"] else ""
        score = scores.get(row["date"], {}).get(row["matchup"])
        if score:
            grade(row, score)
    return sorted(rows, key=lambda row: (row["date"], row["tip_et"], row["matchup"]))


def record(rows):
    wins = sum(r["result"] == "WIN" for r in rows)
    losses = sum(r["result"] == "LOSS" for r in rows)
    pushes = sum(r["result"] == "PUSH" for r in rows)
    pending = sum(r["result"] == "PENDING" for r in rows)
    pct = f"{wins / (wins + losses):.1%}" if wins + losses else "—"
    return f"{wins}–{losses}–{pushes}", pct, pending


def render(rows, today=None):
    today = today or datetime.now(ET).date()
    start = date(season_start(today), 7, 1)
    season = [dict(date=row["date"], era=row["era"], side=side.title(),
                   tier=row[f"{side}_tier"], result=row[f"{side}_result"])
              for row in rows if start <= date.fromisoformat(row["date"]) <= today
              for side in ("over", "under") if row[f"{side}_tier"]]
    yesterday = today - timedelta(days=1)
    windows = [
        ("Last Night", [r for r in season if r["date"] == yesterday.isoformat()]),
        ("Last 7 Days (This Week)", [r for r in season if yesterday - timedelta(days=6) <= date.fromisoformat(r["date"]) <= yesterday]),
        ("Live Era (v2_live)", [r for r in season if r["era"] == "v2_live"]),
        ("Season-to-Date", season),
    ]
    lines = ["# NBA performance", "",
             f"As of {today.isoformat()} ET. Last Night and Last 7 Days use slate dates and exclude today.",
             "Win % = wins / (wins + losses); pushes and pending games are excluded. Final totals include overtime.",
             "Unders are paper-only; alternate availability and prices are not guaranteed.", "",
             "The ledger has one row per game. When both sides qualify, each is counted separately below.", "",
             "Season-to-date covers available published live reports, not a reconstructed backtest. "
             "Published history begins December 12, 2026; the December 11 pre-publication slate had no qualifying picks. "
             "v2_live starts with the December 15, 2026 6:46:19 PM ET model update and is based on the final pre-tip snapshot.",
             ""]
    for title, subset in windows:
        lines.extend([f"## {title}", "", "| Tier / side | W–L–P | Win % | Pending |",
                      "|---|---:|---:|---:|"])
        for label, selection in [("All", subset)] + [
                (tier, [r for r in subset if r["tier"] == tier]) for tier in TIERS
        ] + [(side, [r for r in subset if r["side"] == side]) for side in ("Over", "Under")]:
            wlp, pct, pending = record(selection)
            lines.append(f"| {label} | {wlp} | {pct} | {pending} |")
        lines.append("")
    lines.extend(["Ledger: [`data/nba_settled_log.csv`](../data/nba_settled_log.csv). "
                  "A later pre-tip snapshot replaces an earlier decision, including a change to PASS.", ""])
    return "\n".join(lines)


def main():
    if git("rev-parse", "--is-shallow-repository").strip() == "true":
        raise SystemExit("Full git history is required; run git fetch --unshallow first.")
    rows = build_ledger(historical_decisions())
    output = io.StringIO(newline="")
    writer = csv.DictWriter(output, fieldnames=FIELDS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    LEDGER.parent.mkdir(parents=True, exist_ok=True)
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    LEDGER.write_text(output.getvalue(), encoding="utf-8")
    REPORT.write_text(render(rows), encoding="utf-8")
    pending = sum(row[f"{side}_result"] == "PENDING" for row in rows for side in ("over", "under"))
    print(f"Recorded {len(rows)} games ({pending} pending recommendations).")


if __name__ == "__main__":
    main()
