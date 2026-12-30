"""ESPN pregame injuries, season player rates and scheduled slate check."""

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
import re
from pathlib import Path
import sys
import tempfile

from collect import API, fetch, pregame_dk, scoreboard
from model import ET, instant, number

DEFAULT_PLAYER_PTS36 = 14.0
DEFAULT_PLAYER_DRTG = 113.5
DEFAULT_TEAM_DRTG = 113.5
DEFAULT_TEAM_PACE = 100.0


def _stat_number(value):
    if isinstance(value, dict):
        value = value.get("value", value.get("displayValue", value.get("display_value")))
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        match = re.search(r"-?\d+(?:\.\d+)?", value.replace(",", ""))
        if match:
            return float(match.group())
    return None


def parse_team_statistics(payload):
    """Normalize ESPN team-statistics JSON, including optional athlete categories."""
    metrics = {}
    players = {}

    def collect_stats(node, *, include_athletes=True):
        found = {}
        if isinstance(node, dict):
            if not include_athletes and isinstance(node.get("athlete"), dict):
                return found
            name = node.get("name") or node.get("abbreviation") or node.get("shortDisplayName")
            value = _stat_number(node)
            if name and value is not None:
                found[re.sub(r"[^a-z0-9]", "", str(name).lower())] = value
            for value in node.values():
                found.update(collect_stats(value, include_athletes=include_athletes))
        elif isinstance(node, list):
            for value in node:
                found.update(collect_stats(value, include_athletes=include_athletes))
        return found

    def visit(node):
        if isinstance(node, dict):
            athlete = node.get("athlete")
            if isinstance(athlete, dict) and athlete.get("id"):
                athlete_stats = collect_stats(node)
                players[str(athlete["id"])] = athlete_stats
            for value in node.values():
                visit(value)
        elif isinstance(node, list):
            for value in node:
                visit(value)

    flat = collect_stats(payload, include_athletes=False)
    aliases = {
        "drtg": ("defensiverating", "defensiveratingper100possessions", "avgtotaldefensiverating", "teamdefensiverating", "drtg"),
        "ortg": ("offensiverating", "offensiveratingper100possessions", "avgtotaloffensiverating", "teamoffensiverating", "ortg"),
        "pace": ("pace", "avgpace", "possessionspergame", "teampace"),
    }
    for key, names in aliases.items():
        metrics[key] = next((flat[name] for name in names if name in flat), None)
    if metrics["pace"] is None or not 85 <= metrics["pace"] <= 115:
        metrics["pace"] = DEFAULT_TEAM_PACE
    if metrics["drtg"] is None or not 90 <= metrics["drtg"] <= 140:
        metrics["drtg"] = DEFAULT_TEAM_DRTG
    visit(payload)

    def player_value(stats, *names):
        return next((stats[name] for name in names if name in stats), None)

    def per_game(stats, games, averaged, total):
        value = player_value(stats, *averaged)
        if value is not None:
            return value
        value = player_value(stats, total)
        return value / games if value is not None and games and games > 0 else 0.

    normalized = {}
    for player_id, stats in players.items():
        games_played = player_value(stats, "gamesplayed", "games")
        minutes = player_value(stats, "avgminutes", "avgminutespergame", "minutespergame")
        if minutes is None:
            total_minutes = player_value(stats, "minutes")
            minutes = total_minutes / games_played if total_minutes is not None and games_played and games_played > 0 else None
        if minutes is not None and not 0 <= minutes <= 48:
            minutes = None
        points = player_value(stats, "avgpoints", "avgpointspergame", "pointspergame", "points")
        pts36 = player_value(stats, "pts36", "pointsper36", "pointsper36minutes")
        if pts36 is None:
            avg_points = player_value(stats, "avgpoints", "avgpointspergame", "pointspergame")
            if avg_points is not None and minutes and minutes > 0:
                pts36 = avg_points * 36 / minutes
            elif points is not None:
                total_minutes = player_value(stats, "minutes")
                if total_minutes and total_minutes > 0:
                    pts36 = points * 36 / total_minutes
        drtg = player_value(stats, "defensiverating", "drtg")
        normalized[player_id] = dict(
            pts36=max(5., min(42., pts36)) if pts36 is not None else DEFAULT_PLAYER_PTS36,
            mpg=minutes if minutes is not None else 0.,
            drtg=max(98., min(126., drtg)) if drtg is not None else DEFAULT_PLAYER_DRTG,
            defense_verified=drtg is not None,
            rebounds=per_game(stats, games_played, ("avgrebounds", "reboundspergame"), "rebounds"),
            stocks=per_game(stats, games_played, ("avgsteals", "stealspergame"), "steals")
                   + per_game(stats, games_played, ("avgblocks", "blockspergame"), "blocks"),
            usage=player_value(stats, "usage", "usagepercentage", "usagepct") or 0.,
            pace=(player_value(stats, "pace", "avgpace") if
                  85 <= (player_value(stats, "pace", "avgpace") or 0) <= 115 else metrics["pace"]),
        )
    metrics["drtg"] = metrics["drtg"] or DEFAULT_TEAM_DRTG
    metrics["pace"] = metrics["pace"] or DEFAULT_TEAM_PACE
    metrics["players"] = normalized
    return metrics


def gate(tips, now):
    first = min(tips, default=None)
    return first is not None and 20 <= (first - now).total_seconds() / 60 <= 45


def player_rates(games, cache, today, cutoff, *, replacements=False):
    totals = defaultdict(lambda: [0, 0., 0])
    replacement_totals = defaultdict(lambda: [0., 0., 0., 0., 0., 0., 0., 0., 0., 0., 0.])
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
                        try:
                            entry[8] += float(stats[labels.index("rebounds")])
                            entry[9] += (float(stats[labels.index("steals")])
                                         + float(stats[labels.index("blocks")]))
                        except (ValueError, IndexError, TypeError):
                            pass
                        if team_stops is not None:
                            try:
                                stops = sum(int(stats[i]) for i in defensive_indices)
                                allowed = number(game, "away_points" if abbreviation == game["home"] else "home_points")
                                if allowed is not None:
                                    # A box-score proxy, not an observed on-court defensive rating.
                                    on_court = possessions * minutes / 48
                                    entry[6] += allowed * minutes / 48 - stops + team_stops * minutes / 240
                                    entry[7] += on_court
                                    entry[10] += (number(game, "pace") or number(game, "possessions") or DEFAULT_TEAM_PACE) * on_court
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
                    source=None, team_statistics=None):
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
    pace_adjustments = {"home": 0., "away": 0.}
    replacement_fields = {}
    rates = dict(rates)
    replacement_totals = dict(replacement_totals or {})
    verified_defense = {key for key, values in replacement_totals.items()
                        if len(values) > 7 and values[7] > 0}
    team_statistics = team_statistics or {}
    for side in ("away", "home"):
        team = teams[side]
        live_team = team_statistics.get(str(next(r["team"]["id"] for r in comp["competitors"]
                                                  if r["homeAway"] == side)), {})
        team_drtg = live_team.get("drtg", DEFAULT_TEAM_DRTG)
        team_pace = live_team.get("pace", DEFAULT_TEAM_PACE)
        if not 85 <= team_pace <= 115:
            team_pace = DEFAULT_TEAM_PACE
        for player_id, player in live_team.get("players", {}).items():
            if player.get("defense_verified", "drtg" in player):
                verified_defense.add((team, player_id))
            mpg = player.get("mpg") or 0
            rate = rates.get(player_id, (0, 0, 0))
            if mpg > 0 or player_id in rates:
                use_mpg = mpg or rate[1]
                use_pts36 = player.get("pts36") or (rate[0] * 36 / rate[1] if rate[1] else DEFAULT_PLAYER_PTS36)
                previous = replacement_totals.get((team, player_id), [0.] * 11)
                if not player.get("defense_verified", "drtg" in player) and len(previous) > 7 and previous[7] > 0:
                    use_drtg = 100 * previous[6] / previous[7]
                else:
                    use_drtg = player.get("drtg") or team_drtg
                rates[player_id] = (use_pts36 * use_mpg / 36, use_mpg, max(rate[2], 1))
                possessions = max(team_pace, 1) * use_mpg / 48
                usage = player.get("usage") or (player.get("rebounds", 0) + player.get("stocks", 0) + 10)
                replacement_totals[team, player_id] = [
                    use_pts36 * use_mpg / 36, use_mpg, usage, possessions, previous[4] if len(previous) > 4 else 0,
                    previous[5] if len(previous) > 5 else 1, use_drtg * possessions / 100, possessions,
                    player.get("rebounds", 0), player.get("stocks", 0), player.get("pace", team_pace) * possessions,
                ]
        unavailable = {pid for (s, pid), (_, item) in latest.items()
                       if s == side and str(item.get("status", "")).strip().title() == "Out"}
        questionable = {pid for (s, pid), (_, item) in latest.items()
                        if s == side and str(item.get("status", "")).strip().title() in {"Questionable", "Doubtful"}}
        for player_id in unavailable | questionable:
            if player_id not in rates:
                rates[player_id] = (DEFAULT_PLAYER_PTS36 * 24 / 36, 24., 0)
                possessions = max(team_pace, 1) * 24 / 48
                replacement_totals[team, player_id] = [
                    DEFAULT_PLAYER_PTS36 * 24 / 36, 24., 0., possessions, 0., 1.,
                    DEFAULT_PLAYER_DRTG * possessions / 100, possessions, 0., 0., team_pace * possessions,
                ]
        entries = {pid: values for (abbr, pid), values in replacement_totals.items() if abbr == team}
        rotation = [pid for pid in entries if pid in rates and rates[pid][1] >= 24 and entries[pid][3] > 0]
        creator = max(rotation, key=lambda pid: (entries[pid][2] / entries[pid][3], pid), default=None)
        creator_status = (str(latest[side, creator][1].get("status", "")).strip().title()
                          if (side, creator) in latest else "Active" if creator else "Unknown")
        replacement_fields[f"{side}_creator_status"] = creator_status
        uncertain_players = []
        for pid in sorted(questionable):
            if pid in rates and rates[pid][1] >= 24:
                item = latest[side, pid][1]
                notes.append(f"{side} {item['athlete'].get('displayName', pid)}: {item['status']}, {rates[pid][1]:.1f} MPG")
                uncertain_players.append(dict(name=item["athlete"].get("displayName", pid),
                                              mpg=rates[pid][1], status=str(item["status"]).strip().title()))
        team_history = recent.get(teams[side], [])
        played = team_history[-1][0] - team_history[-1][1] if team_history and team_history[-1] else set()
        live_player_ids = set(live_team.get("players", {}))
        candidate_ids = (played | (set(entries) & live_player_ids)) - unavailable - questionable
        candidates = sorted((pid for pid in candidate_ids if pid in entries and pid in rates
                             and rates[pid][1] < 36), key=lambda pid: (-rates[pid][1], pid))
        capacity = {pid: 36 - rates[pid][1] for pid in candidates}
        gross = offset = 0.
        absent_names = {"Out": [], "Doubtful": []}
        bench_counts = {"Out": 0, "Doubtful": 0}
        status = "No rotation absences"
        for pid in sorted(unavailable):
            item = latest[side, pid][1]
            label = item["athlete"].get("displayName", pid)
            if pid not in rates:
                notes.append(f"{side} {label}: {item['status']}, player rates unavailable")
                status = "Unavailable"
                continue
            minutes = rates[pid][1]
            if minutes < 22:
                notes.append(f"{side} {label}: {item['status']}, {minutes:.1f} MPG")
                status_name = str(item.get("status", "")).title()
                if minutes >= 22:
                    absent_names.setdefault(status_name, []).append(
                        dict(name=label, mpg=minutes, status=status_name))
                else:
                    bench_counts[status_name] = bench_counts.get(status_name, 0) + 1
                continue
            if minutes >= 22:
                absent_names.setdefault(str(item.get("status", "")).title(), []).append(
                    dict(name=label, mpg=minutes, status=str(item.get("status", "")).title()))
            known_games = [game for game in team_history[-7:] if game is not None]
            missed = sum(pid not in played_ids and pid not in unknown
                         for played_ids, unknown in known_games)
            if missed >= 4:
                notes.append(f"{side} {label}: Out, already absent in {missed} recent games")
                continue
            newly_out_anchor = (any(pid in played_ids for played_ids, _ in known_games)
                                and (team, pid) in verified_defense)
            missing = entries.get(pid)
            if missing is None:
                possessions = team_pace * minutes / 48
                missing = [rates[pid][0], minutes, 0., possessions, 0., 1.,
                           DEFAULT_PLAYER_DRTG * possessions / 100, possessions, 0., 0.,
                           team_pace * possessions]
            usable = [p for p in candidates if capacity[p] > 0 and len(entries[p]) >= 8 and entries[p][7] > 0]
            if not missing or len(missing) < 8 or not missing[1] or not missing[7]:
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
                replacement_drtg = (100 * replacement[6] / replacement[7]
                                     if len(replacement) > 7 and replacement[7] else team_drtg)
                missing_drtg = (100 * missing[6] / missing[7]
                                if len(missing) > 7 and missing[7] else DEFAULT_TEAM_DRTG)
                if newly_out_anchor and (missing_drtg < team_drtg or (len(missing) > 9 and missing[9] >= 1.5)):
                    defense[side] += max(0., replacement_drtg - missing_drtg) * assigned / 48 / 5
                replacement_pace = replacement[10] / replacement[7] if len(replacement) > 10 else team_pace
                if not 85 <= replacement_pace <= 115:
                    replacement_pace = team_pace
                pace_adjustments[side] += (replacement_pace - team_pace) * assigned / 48
                if left <= 0:
                    break
            if left > 0:
                offset += DEFAULT_PLAYER_PTS36 / 36 * left
                missing_drtg = 100 * missing[6] / missing[7]
                if newly_out_anchor and (missing_drtg < team_drtg or (len(missing) > 9 and missing[9] >= 1.5)):
                    defense[side] += max(0., DEFAULT_PLAYER_DRTG - missing_drtg) * left / 48 / 5
            offset += .25 * lost
            if status != "Unavailable":
                status = "Applied"
            notes.append(f"{side} {label}: {item['status']}, {minutes:.1f} MPG, PTS/36 {missing[0] * 36 / missing[1]:.1f}, estimated DRtg {100 * missing[6] / missing[7]:.1f}")
        adjustments[side] = gross + offset
        if defense[side] > 0:
            defense[side] = min(4.5, max(1.5, defense[side]))
        defense_points = defense[side]
        replacement_fields.update({f"{side}_injury_gross": gross, f"{side}_replacement_offset": offset,
                                   f"{side}_replacement_status": status,
                                   f"{side}_replacement_detail": f"estimated opponent scoring impact {defense[side]:+.2f} points",
                                   f"{side}_defense_adj_per100": defense[side],
                                   f"{side}_defense_collapse_points": defense_points,
                                   f"{side}_defense_collapse_verified": bool(defense_points),
                                   f"{side}_pace_adjustment": max(0., pace_adjustments[side]),
                                   f"{side}_team_drtg": team_drtg, f"{side}_team_pace": team_pace,
                                   f"{side}_out_players": absent_names["Out"],
                                   f"{side}_doubtful_players": [p for p in uncertain_players if p["status"] == "Doubtful"],
                                   f"{side}_questionable_players": [p for p in uncertain_players if p["status"] == "Questionable"],
                                   f"{side}_bench_out_count": bench_counts["Out"],
                                   f"{side}_bench_doubtful_count": bench_counts["Doubtful"]})
    detail = " | ".join(notes) or "No Out/Doubtful players listed by ESPN"
    return dict(slate_order=str(order), injury_review="Adjusted" if any(adjustments.values()) or any(defense.values()) else "Clear",
                injury_review_utc=capture.isoformat(), injury_source=f"ESPN {source} | {detail}",
                away_points_adj=str(adjustments["away"]), home_points_adj=str(adjustments["home"]),
                injury_auto_status="ESPN_REVIEWED",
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
            live_stats = {}
            for competitor in comp["competitors"]:
                team_id = str(competitor["team"]["id"])
                try:
                    with tempfile.TemporaryDirectory() as tmp:
                        team_data = fetch(f"teams/{team_id}/statistics", Path(tmp) / "team_stats.json")
                    live_stats[team_id] = parse_team_statistics(team_data)
                except (OSError, ValueError, TypeError, KeyError) as err:
                    print(f"ESPN team stats unavailable for {team_id}: {type(err).__name__}", file=sys.stderr)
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
                                     replacement_totals, source=source, team_statistics=live_stats)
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
