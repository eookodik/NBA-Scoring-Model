"""ESPN pregame injuries, season player rates and scheduled slate check."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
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
    replacement_totals = defaultdict(lambda: [0., 0., 0., 0., 0., 0., 0., 0.])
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
                try:
                    defensive_indices = [labels.index("steals"), labels.index("blocks")]
                    team_stops = sum(sum(int(a["stats"][i]) for i in defensive_indices)
                                     for a in group["athletes"] if not a.get("didNotPlay"))
                except (KeyError, ValueError, TypeError, IndexError):
                    defensive_indices, team_stops = [], None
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
                        if team_stops is not None:
                            try:
                                stops = sum(int(stats[i]) for i in defensive_indices)
                                allowed = number(game, "away_points" if abbreviation == game["home"] else "home_points")
                                if allowed is not None:
                                    # A box-score proxy, not an observed on-court defensive rating.
                                    on_court = possessions * minutes / 48
                                    entry[6] += allowed * minutes / 48 - stops + team_stops * minutes / 240
                                    entry[7] += on_court
                            except (ValueError, TypeError, IndexError):
                                pass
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


def injury_override(payload, comp, rates, recent, capture, game_id, order, replacement_totals=None,
                    source=None):
    source = source or f"{API}/summary?event={game_id}"
    if not isinstance(payload.get("injuries"), list):
        return dict(injury_auto_status="UNAVAILABLE")
    sides = {str(r["team"]["id"]): r["homeAway"] for r in comp["competitors"]}
    teams = {r["homeAway"]: r["team"]["abbreviation"] for r in comp["competitors"]}
    latest = {}
    notes = []
    for team in payload["injuries"]:
        team_info = team.get("team", team)
        if not team_info.get("id"):
            raise ValueError("ESPN injury team is missing its ID")
        side = sides.get(str(team_info.get("id", "")))
        if not side:
            continue
        for injury in team.get("injuries", []):
            athlete = injury["athlete"]
            key = (side, str(athlete["id"]))
            stamp = instant(injury["date"]) if injury.get("date") else capture
            previous = latest.get(key)
            if stamp <= capture and (previous is None or stamp > previous[0]):
                latest[key] = (stamp, injury)
    adjustments = {"home": 0., "away": 0.}
    defense = {"home": 0., "away": 0.}
    replacement_fields = {}
    for side in ("away", "home"):
        team = teams[side]
        entries = {pid: values for (abbr, pid), values in (replacement_totals or {}).items() if abbr == team}
        rotation = [pid for pid in entries if pid in rates and rates[pid][1] >= 24 and entries[pid][3] > 0]
        creator = max(rotation, key=lambda pid: (entries[pid][2] / entries[pid][3], pid), default=None)
        creator_status = (str(latest[side, creator][1].get("status", "")).strip().title()
                          if (side, creator) in latest else "Active" if creator else "Unknown")
        replacement_fields[f"{side}_creator_status"] = creator_status
        unavailable = {pid for (s, pid), (_, item) in latest.items()
                       if s == side and str(item.get("status", "")).strip().title() in {"Out", "Doubtful"}}
        questionable = {pid for (s, pid), (_, item) in latest.items()
                        if s == side and str(item.get("status", "")).strip().title() == "Questionable"}
        for pid in questionable:
            if pid in rates and rates[pid][1] >= 24:
                item = latest[side, pid][1]
                notes.append(f"{side} {item['athlete'].get('displayName', pid)}: Questionable, {rates[pid][1]:.1f} MPG")
        team_history = recent.get(teams[side], [])
        played = team_history[-1][0] - team_history[-1][1] if team_history and team_history[-1] else set()
        candidates = sorted((pid for pid in played - unavailable - questionable if pid in entries and pid in rates
                             and rates[pid][1] < 36), key=lambda pid: (-rates[pid][1], pid))
        capacity = {pid: 36 - rates[pid][1] for pid in candidates}
        gross = offset = 0.
        status = "No rotation absences"
        for pid in sorted(unavailable):
            item = latest[side, pid][1]
            label = item["athlete"].get("displayName", pid)
            if pid not in rates:
                notes.append(f"{side} {label}: {item['status']}, player rates unavailable")
                status = "Unavailable"
                continue
            minutes = rates[pid][1]
            if minutes < 24:
                notes.append(f"{side} {label}: {item['status']}, {minutes:.1f} MPG")
                continue
            missing = entries.get(pid)
            usable = [p for p in candidates if capacity[p] > 0 and len(entries[p]) >= 8 and entries[p][7] > 0]
            if (not missing or len(missing) < 8 or not missing[1] or not missing[7]
                    or sum(capacity[p] for p in usable) < minutes):
                notes.append(f"{side} {label}: {item['status']}, replacement rates or minutes unavailable")
                status = "Unavailable"
                continue
            lost = missing[0] / missing[1] * minutes
            gross -= lost
            left = minutes
            for candidate in usable:
                replacement = entries[candidate]
                assigned = min(left, capacity[candidate])
                capacity[candidate] -= assigned
                left -= assigned
                offset += replacement[0] / replacement[1] * assigned
                defense[side] += (100 * replacement[6] / replacement[7] - 100 * missing[6] / missing[7]) * assigned / 48 / 5
                if left <= 0:
                    break
            offset += .25 * lost
            if status != "Unavailable":
                status = "Applied"
            notes.append(f"{side} {label}: {item['status']}, {minutes:.1f} MPG, PTS/36 {missing[0] * 36 / missing[1]:.1f}, estimated DRtg {100 * missing[6] / missing[7]:.1f}")
        adjustments[side] = gross + offset
        replacement_fields.update({f"{side}_injury_gross": gross, f"{side}_replacement_offset": offset,
                                   f"{side}_replacement_status": status,
                                   f"{side}_replacement_detail": f"estimated defensive rating impact {defense[side]:+.2f} per 100 possessions",
                                   f"{side}_defense_adj_per100": defense[side]})
    detail = " | ".join(notes) or "No Out/Doubtful players listed by ESPN"
    return dict(slate_order=str(order), injury_review="Adjusted" if any(adjustments.values()) else "Clear",
                injury_review_utc=capture.isoformat(), injury_source=f"ESPN {source} | {detail}",
                away_points_adj=str(adjustments["away"]), home_points_adj=str(adjustments["home"]),
                injury_auto_status=("INCOMPLETE" if any(replacement_fields[f"{side}_replacement_status"] == "Unavailable"
                                                       for side in ("away", "home")) else "ESPN_REVIEWED"),
                **replacement_fields)


def validate_injuries(payload):
    if not isinstance(payload, dict) or not isinstance(payload.get("injuries"), list):
        raise ValueError("ESPN injuries array missing")
    for group in payload["injuries"]:
        if not isinstance(group, dict) or not isinstance(group.get("team"), dict) or not group["team"].get("id"):
            raise ValueError("ESPN injury group missing team ID")
        if not isinstance(group.get("injuries"), list):
            raise ValueError("ESPN team injuries array missing")
        for item in group["injuries"]:
            if (not isinstance(item, dict) or not isinstance(item.get("athlete"), dict)
                    or not item["athlete"].get("id") or not isinstance(item.get("status"), str)):
                raise ValueError("ESPN injury entry missing athlete ID or status")
            if item.get("date"):
                instant(item["date"])
    return payload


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
    try:
        with tempfile.TemporaryDirectory() as tmp:
            injuries = validate_injuries(fetch("injuries", Path(tmp) / "injuries.json"))
    except (OSError, ValueError, TypeError, AttributeError) as err:
        print(f"ESPN injury feed unavailable: {type(err).__name__}: {err}", file=sys.stderr)
        injuries = None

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
            game.update({key: value for key, value in market.items() if value is not None})
            current = number(game, "dk_pregame_current")
            alt = exact_dk_alt(data, current - 3 if current is not None else None, capture, key)
            feed = injuries
            source = f"{API}/injuries"
            if feed is None:
                try:
                    feed = validate_injuries(data)
                    source = f"{API}/summary?event={key}"
                except ValueError as err:
                    print(f"ESPN summary injuries unavailable for {key}: {err}", file=sys.stderr)
                    return key, {}, alt
            injury = injury_override(feed, comp, rates, recent, capture, key, order,
                                     replacement_totals, source=source)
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
            if event["season"]["year"] == args.season
            and instant(event["date"]).astimezone(ET).date() == today
            and event["status"]["type"]["name"] not in {"STATUS_POSTPONED", "STATUS_CANCELED"}]
    print("true" if gate(tips, now) else "false")


if __name__ == "__main__":
    main()
