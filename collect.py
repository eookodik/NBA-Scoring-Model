"""Collect ESPN schedules and final team boxes using only the standard library."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import csv
from datetime import date, datetime, timedelta, timezone
import gzip
import json
from math import isfinite
from pathlib import Path
import time
from urllib.request import Request, urlopen

API = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"


def fetch(endpoint, path):
    if path.exists():
        return json.loads(path.read_bytes())
    for attempt in range(3):
        try:
            with urlopen(Request(f"{API}/{endpoint}", headers={"User-Agent": "Mozilla/5.0"}), timeout=18) as response:
                data = response.read()
            if data.startswith(b"\x1f\x8b"):
                data = gzip.decompress(data)
            result = json.loads(data)
            path.write_bytes(data)
            return result
        except (OSError, ValueError):
            if attempt == 2:
                raise
            time.sleep(1 + attempt)


def scoreboard(day, cache, refresh):
    path = cache / "days" / f"{day:%Y%m%d}.json"
    if refresh and path.exists():
        path.unlink()
    data = fetch(f"scoreboard?dates={day:%Y%m%d}", path)
    captured = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat()
    return [(event, captured) for event in data["events"]]


def total_at(odds, point):
    raw = odds.get("total", {}).get("over", {}).get(point, {}).get("line")
    return float(raw[1:]) if raw and raw.startswith("o") else None


def parse_box(team):
    stats = {item["name"]: item["displayValue"] for item in team["statistics"]}
    fga = int(stats["fieldGoalsMade-fieldGoalsAttempted"].split("-")[1])
    fta = int(stats["freeThrowsMade-freeThrowsAttempted"].split("-")[1])
    return fga + .44 * fta - int(stats["offensiveRebounds"]) + int(stats["totalTurnovers"])


def pregame_dk(competition, tip, captured):
    if competition["status"]["type"]["name"] != "STATUS_SCHEDULED":
        return {}
    if datetime.fromisoformat(captured) >= datetime.fromisoformat(tip.replace("Z", "+00:00")):
        return {}
    book = next((r for r in competition.get("odds", []) if r.get("provider", {}).get("name") == "DraftKings"), {})
    total = book.get("total", {})
    over = total.get("over", {}).get("close", {})
    opening = total_at(book, "open")
    current = book.get("overUnder")
    if current is None:
        current = total_at(book, "close")
    price = over.get("odds") if current is not None and current == total_at(book, "close") else None
    try:
        spread = float(book["spread"])
        favorite = book.get("homeTeamOdds", {}).get("favorite")
        home_spread = ((-abs(spread) if favorite else abs(spread))
                       if isfinite(spread) and isinstance(favorite, bool) else None)
    except (KeyError, ValueError, TypeError):
        home_spread = None
    return dict(dk_pregame_open=opening,
                dk_pregame_open_over_price=total.get("over", {}).get("open", {}).get("odds") if opening is not None else None,
                dk_pregame_open_under_price=total.get("under", {}).get("open", {}).get("odds") if opening is not None else None, dk_pregame_current=current, dk_pregame_main_over_price=price,
                dk_pregame_capture_utc=captured if current is not None else None, home_spread=home_spread)


def extract(event, cache, captured):
    comp = event["competitions"][0]
    teams = {team["homeAway"]: team for team in comp["competitors"]}
    home, away = teams["home"], teams["away"]
    game_id = event["id"]
    summary_endpoint = f"summary?event={game_id}"
    row = dict(game_id=game_id, tip_utc=event["date"], away=away["team"]["abbreviation"],
               home=home["team"]["abbreviation"], neutral=int(comp.get("neutralSite", False)),
               source=f"{API}/{summary_endpoint}", away_points=None, home_points=None,
               away_2h=None, home_2h=None, margin_q3=None, periods=None, ot_points=None, possessions=None,
               archived_book=None, archived_open=None, archived_close=None, box_status="Scheduled",
               dk_pregame_open=None, dk_pregame_open_over_price=None, dk_pregame_open_under_price=None, dk_pregame_current=None, dk_pregame_main_over_price=None, dk_pregame_capture_utc=None, home_spread=None)
    row.update(pregame_dk(comp, event["date"], captured))
    if not comp["status"]["type"]["completed"] or comp["status"]["type"]["name"] != "STATUS_FINAL":
        return row
    home_periods, away_periods = ([int(item["value"]) for item in team["linescores"]] for team in (home, away))
    row.update(away_points=int(away["score"]), home_points=int(home["score"]),
               away_2h=sum(away_periods[2:4]), home_2h=sum(home_periods[2:4]),
               margin_q3=abs(sum(home_periods[:3])-sum(away_periods[:3])), periods=len(home_periods), ot_points=sum(home_periods[4:])+sum(away_periods[4:]))
    try:
        summary = fetch(summary_endpoint, cache / "boxes" / f"{game_id}.json")
        boxes = summary["boxscore"]["teams"]
        if len(boxes) != 2:
            raise ValueError("Expected two team boxes")
        row.update(possessions=round(sum(map(parse_box, boxes))/2, 2), box_status="Complete")
        archived = next((book for book in summary.get("pickcenter", []) if total_at(book, "close") is not None), {})
        row.update(archived_book=archived.get("provider", {}).get("name"),
                   archived_open=total_at(archived, "open"), archived_close=total_at(archived, "close"))
    except (OSError, KeyError, ValueError) as error:
        row["box_status"] = f"Unavailable ({type(error).__name__})"
    return row


def write_csv(path, rows):
    if not rows:
        raise ValueError(f"No rows for {path}")
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--start", type=date.fromisoformat, required=True)
    parser.add_argument("--end", type=date.fromisoformat, required=True)
    parser.add_argument("--season", type=int, required=True, help="Season ending year")
    parser.add_argument("--cache", type=Path, default=Path("cache"))
    parser.add_argument("--output", default="games.csv")
    parser.add_argument("--workers", type=int, default=12)
    parser.add_argument("--refresh-from", type=date.fromisoformat)
    args = parser.parse_args()
    for sub in ("days", "boxes"):
        (args.cache / sub).mkdir(parents=True, exist_ok=True)
    days = [args.start + timedelta(days=i) for i in range((args.end - args.start).days + 1)]
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futures = [pool.submit(scoreboard, day, args.cache, args.refresh_from is not None and day >= args.refresh_from) for day in days]
        events = {}
        for future in futures:
            for event, captured in future.result():
                if (event["season"]["year"] == args.season
                        and event["status"]["type"]["name"] not in {"STATUS_POSTPONED", "STATUS_CANCELED"}):
                    events[event["id"]] = (event, captured)
        rows = list(pool.map(lambda pair: extract(pair[0], args.cache, pair[1]), events.values()))
    write_csv(args.output, sorted(rows, key=lambda row: (row["tip_utc"], row["game_id"])))


if __name__ == "__main__":
    main()
