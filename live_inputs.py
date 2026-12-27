"""ESPN pregame injuries, season player rates and scheduled slate check."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from math import isclose
from pathlib import Path
import sys
import tempfile

from collect import API, fetch, pregame_dk, scoreboard
from model import ET, instant, number


def gate(tips, now):
    first = min(tips, default=None)
    return first is not None and 20 <= (first - now).total_seconds() / 60 <= 45


def player_rates(games, cache, today, cutoff, *, replacements=False):
    totals = defaultdict(lambda: [0, 0., 0])
    replacement_totals = defaultdict(lambda: [0., 0., 0., 0., 0., 0.])
    recent = defaultdict(list)
    for game in sorted(games, key=lambda row: (instant(row["tip_utc"]), row["game_id"])):
        if not game["home_points"] or instant(game["tip_utc"]).astimezone(ET).date() >= today:
            continue
        game_players = {game["away"]: None, game["home"]: None}
        path = cache / "boxes" / f"{game['game_id']}.json"
        if not path.exists():
            for team in game_players:
                recent[team].append(None)
            continue
        payload = json.loads(path.read_bytes())
        final = next((play.get("wallclock") for play in reversed(payload.get("plays", []))
                      if play.get("text") == "End of Game" and play.get("wallclock")), None)
        if not final:
            for team in game_players:
                recent[team].append(None)
            continue
        if instant(final) >= cutoff:
            for team in game_players:
                recent[team].append(None)
            continue
        for team in payload["boxscore"].get("players", []):
            abbreviation = team["team"]["abbreviation"]
            if abbreviation not in game_players:
                continue
            for group in team["statistics"]:
                labels = group.get("keys", [])
                if "points" not in labels or "minutes" not in labels or not group.get("athletes"):
                    continue
                if game_players[abbreviation] is None:
                    game_players[abbreviation] = (set(), set())
                played, unknown = game_players[abbreviation]
                min_index, pts_index = labels.index("minutes"), labels.index("points")
                for athlete in group["athletes"]:
                    player_id = str(athlete["athlete"]["id"])
                    stats = athlete.get("stats", [])
                    if athlete.get("didNotPlay"):
                        continue
                    if len(stats) <= max(min_index, pts_index):
                        unknown.add(player_id)
                        continue
                    raw_minutes = stats[min_index]
                    try:
                        if ":" in raw_minutes:
                            minutes, seconds = map(int, raw_minutes.split(":"))
                            minutes += seconds / 60
                        else:
                            minutes = float(raw_minutes)
                        points = int(stats[pts_index])
                    except (TypeError, ValueError):
                        unknown.add(player_id)
                        continue
                    # Zero can be a rounded-down appearance in ESPN's player box.
                    played.add(player_id)
                    entry = totals[player_id]
                    entry[0] += points
                    entry[1] += minutes
                    entry[2] += 1
                    if replacements:
                        try:
                            fga = int(stats[labels.index("fieldGoalsMade-fieldGoalsAttempted")].split("-")[1])
                            fta = int(stats[labels.index("freeThrowsMade-freeThrowsAttempted")].split("-")[1])
                            made, attempted = map(int, stats[labels.index("threePointFieldGoalsMade-threePointFieldGoalsAttempted")].split("-"))
                            turnovers = int(stats[labels.index("turnovers")])
                            possessions = number(game, "possessions")
                            if minutes <= 0 or not possessions or possessions <= 0:
                                continue
                        except (ValueError, IndexError, TypeError, AttributeError):
                            continue
                        entry = replacement_totals[abbreviation, player_id]
                        for i, value in enumerate((points, minutes, fga + .44 * fta + turnovers,
                                                   possessions * minutes / 48, made, attempted)):
                            entry[i] += value
        for team, players in game_players.items():
            recent[team].append(players)
    rates = {key: (points / games_played, minutes / games_played, games_played)
             for key, (points, minutes, games_played) in totals.items()}
    recent = {team: games[-7:] for team, games in recent.items()}
    if replacements:
        return rates, recent, replacement_totals
    return rates, recent


def heavy_starters(games, cache, minutes=36):
    """Starters with at least `minutes` in a team's game the previous ET day, keyed by (next game id, side)."""
    last = {}
    counts = {}
    for game in sorted(games, key=lambda row: (instant(row["tip_utc"]), row["game_id"])):
        day = instant(game["tip_utc"]).astimezone(ET).date()
        for side in ("away", "home"):
            previous = last.get(game[side])
            if previous and (day - previous[0]).days == 1:
                counts[game["game_id"], side] = starters_over(cache / "boxes" / f"{previous[1]}.json", game[side], minutes)
        for team in (game["away"], game["home"]):
            last[team] = (day, game["game_id"])
    return {key: count for key, count in counts.items() if count}


def starters_over(path, team, minutes):
    if not path.exists():
        return 0
    payload = json.loads(path.read_bytes())
    count = 0
    for entry in payload.get("boxscore", {}).get("players", []):
        if entry["team"]["abbreviation"] != team:
            continue
        for group in entry["statistics"]:
            labels = group.get("keys", [])
            if "minutes" not in labels:
                continue
            index = labels.index("minutes")
            for athlete in group.get("athletes", []):
                stats = athlete.get("stats", [])
                if not athlete.get("starter") or athlete.get("didNotPlay") or len(stats) <= index:
                    continue
                try:
                    raw = stats[index]
                    played = int(raw.split(":")[0]) + int(raw.split(":")[1]) / 60 if ":" in raw else float(raw)
                except (TypeError, ValueError, IndexError):
                    continue
                count += played >= minutes
    return count


def penalty(ppg, status):
    full = 1.0 if ppg >= 20 else .5 if ppg >= 14 else 0
    return full if status == "Out" else full / 2


def injury_override(payload, comp, rates, recent, capture, game_id, order, replacement_totals=None):
    source = f"{API}/summary?event={game_id}"
    if not isinstance(payload.get("injuries"), list):
        return dict(injury_auto_status="UNAVAILABLE")
    sides = {str(r["team"]["id"]): r["homeAway"] for r in comp["competitors"]}
    teams = {r["homeAway"]: r["team"]["abbreviation"] for r in comp["competitors"]}
    adjustments = {"home": 0., "away": 0.}
    latest = {}
    notes = []
    for team in payload["injuries"]:
        side = sides.get(str(team["team"]["id"]))
        if not side:
            continue
        for injury in team.get("injuries", []):
            athlete = injury["athlete"]
            key = (side, str(athlete["id"]))
            stamp = instant(injury["date"]) if injury.get("date") else capture
            previous = latest.get(key)
            if stamp <= capture and (previous is None or stamp > previous[0]):
                latest[key] = (stamp, injury)
    for (side, player_id), (_, injury) in latest.items():
        status = str(injury.get("status", "")).strip().title()
        if status not in {"Out", "Doubtful"}:
            continue
        athlete = injury["athlete"]
        label = athlete.get("displayName") or athlete.get("fullName") or player_id
        if player_id not in rates:
            notes.append(f"{side} {label}: {status}, no prior player box rate")
            continue
        ppg, mpg, games_played = rates[player_id]
        history = recent.get(teams[side], [])
        missed = sum(player_id not in played and player_id not in unknown
                     for entry in history if entry is not None for played, unknown in [entry])
        points = 0 if missed >= 4 else penalty(ppg, status)
        adjustments[side] -= points
        incomplete = sum(entry is None or player_id in entry[1] for entry in history)
        notes.append(f"{side} {label}: {status}, {ppg:.1f} PPG, {mpg:.1f} MPG, {games_played} GP, "
                     f"{missed} missed in last {len(history)} ({incomplete} unknown), −{points:g} pts")
    for side, points in adjustments.items():
        if points < -2.5:
            notes.append(f"{side}: team deduction capped at −2.5 pts")
            adjustments[side] = -2.5
    replacement_fields = {}
    for side in ("away", "home"):
        gross = adjustments[side]
        offset = 0.
        status = "No deduction" if not gross else "Unavailable"
        detail = ""
        team_history = recent.get(teams[side], [])
        if gross and replacement_totals is not None and team_history and team_history[-1] is not None:
            unavailable = {player_id for (s, player_id), (_, item) in latest.items()
                           if s == side and str(item.get("status", "")).strip().title() in {"Out", "Doubtful"}}
            played, unknown = team_history[-1]
            candidates = sorted((player_id for player_id in played - unknown - unavailable if player_id in rates),
                                key=lambda player_id: (-rates[player_id][0], player_id))[:6]
            entries = [replacement_totals.get((teams[side], player_id)) for player_id in candidates]
            if len(entries) == 6 and all(entry and entry[1] > 0 and entry[3] > 0 for entry in entries):
                attempts = sum(entry[5] for entry in entries)
                usages = [entry[2] / entry[3] for entry in entries]
                if attempts > 0 and sum(usages) > 0:
                    pts36 = sum((entry[0] * 36 / entry[1]) * usage
                                for entry, usage in zip(entries, usages)) / sum(usages)
                    three = sum(entry[4] for entry in entries) / attempts
                    usage = sum(usages) / 6
                    offset = (-gross * .5 if pts36 >= 16.5 or isclose(pts36, 16.5, rel_tol=0, abs_tol=1e-12)
                              or sum(entry[4] for entry in entries) * 100 >= 37 * attempts else 0.)
                    status = "Applied" if offset else "Below threshold"
                    detail = f"PTS/36 {pts36:.2f}, usage {usage:.1%}, 3P {three:.1%} ({int(attempts)} attempts)"
        adjustments[side] += offset
        replacement_fields.update({f"{side}_injury_gross": gross, f"{side}_replacement_offset": offset,
                                   f"{side}_replacement_status": status, f"{side}_replacement_detail": detail})
    detail = " | ".join(notes) or "No Out/Doubtful players listed by ESPN"
    return dict(slate_order=str(order), injury_review="Adjusted" if any(adjustments.values()) else "Clear",
                injury_review_utc=capture.isoformat(), injury_source=f"ESPN {source} | {detail}",
                away_points_adj=str(adjustments["away"]), home_points_adj=str(adjustments["home"]),
                injury_auto_status="ESPN_REVIEWED", **replacement_fields)


def exact_dk_alt(payload, target, capture, game_id):
    if target is None:
        return None
    # Require a separately identified alternate market from DraftKings.
    for book in payload.get("pickcenter", []):
        if book.get("provider", {}).get("name") != "DraftKings":
            continue
        for market in book.get("alternateTotals", []):
            over = market.get("over", {})
            raw = over.get("line")
            price = over.get("odds")
            try:
                line = float(str(raw).lstrip("oO"))
                price = int(str(price))
            except (ValueError, TypeError):
                continue
            if line == target and abs(price) >= 100:
                return dict(game_id=game_id, captured_utc=capture.isoformat(),
                            source=f"ESPN DraftKings alternate market {API}/summary?event={game_id}",
                            dk_alt_over_line=str(line), dk_alt_over_price=str(price), placed_stake="")
    return None


def load_live_inputs(games, cache, today):
    now = datetime.now(timezone.utc)
    slate = [g for g in games if instant(g["tip_utc"]).astimezone(ET).date() == today]
    first = min((instant(g["tip_utc"]) for g in slate), default=None)
    pending = [g for g in slate if not g["home_points"] and instant(g["tip_utc"]) > now]
    in_window = first is not None and 0 < (first - now).total_seconds() <= 45 * 60
    if not pending:
        return {}, {}, in_window
    rates, recent, replacement_totals = player_rates(games, cache, today, now, replacements=True)

    def refresh(item):
        order, game = item
        key = game["game_id"]
        game["injury_auto_status"] = "UNAVAILABLE"
        game["auto_pregame"] = True
        try:
            with tempfile.TemporaryDirectory() as tmp:
                data = fetch(f"summary?event={key}", Path(tmp) / "summary.json")
            capture = datetime.now(timezone.utc)
            comp = data["header"]["competitions"][0]
            if str(comp["id"]) != key or capture >= instant(game["tip_utc"]):
                return key, {}, None
            if comp["status"]["type"]["name"] != "STATUS_SCHEDULED":
                return key, {}, None
            market = pregame_dk(dict(comp, odds=data.get("pickcenter", [])), game["tip_utc"], capture.isoformat())
            if market.get("dk_pregame_current") is not None:
                game.update({key: value for key, value in market.items() if value is not None})
            current = number(game, "dk_pregame_current")
            alt = exact_dk_alt(data, current - 3 if current is not None else None, capture, key)
            injury = injury_override(data, comp, rates, recent, capture, key, order, replacement_totals)
            game["injury_auto_status"] = injury.pop("injury_auto_status")
            return key, injury, alt
        except (OSError, KeyError, TypeError, ValueError, IndexError) as err:
            print(f"Pregame ESPN summary unavailable for {key}: {type(err).__name__}", file=sys.stderr)
            return key, {}, None

    with ThreadPoolExecutor(max_workers=8) as workers:
        records = list(workers.map(refresh, enumerate(pending, 1)))
    return ({key: injury for key, injury, _ in records if injury},
            {key: alt for key, _, alt in records if alt}, in_window)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--season", type=int, required=True)
    args = parser.parse_args()
    now = datetime.now(timezone.utc)
    today = now.astimezone(ET).date()
    with tempfile.TemporaryDirectory() as tmp:
        (Path(tmp) / "days").mkdir()
        events = scoreboard(today, Path(tmp), False)
    tips = [instant(event["date"]) for event, _ in events
            if event["season"]["year"] == args.season and event["season"]["type"] == 2
            and instant(event["date"]).astimezone(ET).date() == today
            and event["status"]["type"]["name"] not in {"STATUS_POSTPONED", "STATUS_CANCELED"}]
    print("true" if gate(tips, now) else "false")


if __name__ == "__main__":
    main()
