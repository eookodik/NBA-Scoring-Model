"""Persist pre-tip market decisions and settle them against ESPN finals."""

import csv
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys

from model import ET, instant
from slate_report import clean_saved_injuries, matchup_name

LEGACY_LEDGER = Path(__file__).resolve().parent / "data/nba_settled_log.csv"
FIELDS = ("game_id", "date", "start_et", "matchup", "market", "main_line",
          "buy_down_line", "book", "away_proj", "home_proj", "total_proj", "edge",
          "odds", "four_factors_probability", "market_blend_probability", "win_probability", "composite_score",
          "decision", "tier", "block_code", "reason", "result",
          "away_score", "home_score")


def compact_reason(row, *, side=None, code=None, edge=None):
    if code:
        return code.replace("_", " ").title()
    from slate_report import TEAM_NAMES, injury_description

    parts = []
    pace, prior = row.get("pace"), row.get("league_pace")
    if pace is not None and prior is not None:
        if pace - prior >= .5:
            parts.append("fast pace")
        elif prior - pace >= .5:
            parts.append("slow pace")

    for team_side in ("away", "home"):
        collapse = float(row.get(f"{team_side}_defense_collapse_points") or 0)
        if collapse <= 0:
            continue
        team = TEAM_NAMES.get(row.get(team_side), row.get(team_side, "Team"))
        out = row.get(f"{team_side}_out_players") or []
        player = injury_description(out[0]) if isinstance(out, (list, tuple)) and out else None
        parts.append(f"{team}: {player} (def out)" if player else f"{team} def out")

    if not any("def out" in part for part in parts):
        for team_side in ("away", "home"):
            gross = float(row.get(f"{team_side}_injury_gross") or 0)
            if gross >= 0:
                continue
            team = TEAM_NAMES.get(row.get(team_side), row.get(team_side, "Team"))
            out = row.get(f"{team_side}_out_players") or []
            player = injury_description(out[0]) if isinstance(out, (list, tuple)) and out else None
            parts.append(f"{team}: {player}" if player else f"{team} scorer out")

    move = row.get("market_move")
    if move is not None and abs(move) > .01:
        parts.append("line steam up" if move > 0 else "line steam down")

    price = row.get(f"fd_{side}_price")
    if price is None:
        parts.append("price unavailable")
    elif price < -110:
        parts.append("high vig")

    if not parts:
        return "No decisive matchup factor"
    reason = "; ".join(parts[:4])
    return " ".join(reason.split()[:10])


def historical_rows(path):
    if not path.exists():
        return []
    records = []
    with path.open(newline="", encoding="utf-8-sig") as handle:
        for row in csv.DictReader(handle):
            for side in ("over", "under"):
                tier, target, result = (row.get(f"{side}_{suffix}", "") for suffix in ("tier", "target", "result"))
                if not tier or not target or result not in {"WIN", "LOSS", "PUSH"}:
                    continue
                game_id = row.get("espn_event_id") or f"legacy:{row['date']}:{row['matchup']}"
                records.append(dict(game_id=game_id, date=row["date"], start_et=row["tip_et"],
                                    matchup=row["matchup"], market=side.title(), buy_down_line=target,
                                    decision="PLAY" if tier in {"PLAY", "STRONG LEAN"} else "PASS",
                                    tier=tier, reason=("Historical published rating; Under was paper-only"
                                                       if side == "under" else "Historical published rating"),
                                    result=result, away_score=row.get("away_score", ""),
                                    home_score=row.get("home_score", "")))
    return records


def invalidate_bad_snapshot(row):
    if row.get("total_proj") in (None, ""):
        return
    try:
        away, home, total = (float(row[key]) for key in ("away_proj", "home_proj", "total_proj"))
        valid = (0 <= away <= 200 and 0 <= home <= 200 and 0 <= total <= 400
                 and abs(away + home - total) <= .01)
    except (TypeError, ValueError, KeyError):
        valid = False
    if not valid:
        row.update(away_proj="", home_proj="", total_proj="", edge="", odds="", composite_score="",
                   four_factors_probability="", market_blend_probability="", win_probability="",
                   decision="PASS", tier="PASS", block_code="INVALID_SNAPSHOT",
                   reason="Invalid pre-tip projection; not eligible for grading", result="INVALID_SNAPSHOT")


def decisions(rows, day):
    records = []
    for row in rows:
        if row["forecast_date_et"] != day.isoformat():
            continue
        for side in ("over", "under"):
            target = row[f"fd_{side}_target"]
            tier = row[f"fd_{side}_rating"]
            active = tier in {"TOP PRIORITY", "PLAY", "STRONG LEAN", "LEAN"}
            code = "MARKET_UNAVAILABLE" if target is None else ""
            edge = row.get(f"fd_{side}_edge")
            price = row.get(f"fd_{side}_price")
            reason = compact_reason(
                dict(row, **{f"{team_side}_{field}": row.get(f"{team_side}_{field}")
                             for team_side in ("away", "home")
                             for field in ("out_players", "doubtful_players", "bench_out_count",
                                           "bench_doubtful_count", "defense_collapse_points",
                                           "pace_adjustment")}),
                side=side, code=code, edge=edge)
            records.append(dict(game_id=row["game_id"], date=day.isoformat(),
                                start_et=row["tip_et"], matchup=matchup_name(row),
                                market=side.title(), main_line=row["fd_total"], buy_down_line=target,
                                book=row.get("market_book", ""),
                                away_proj=row["four_factors_away"], home_proj=row["four_factors_home"],
                                total_proj=row["four_factors"], edge=edge, odds=price,
                                four_factors_probability=row[f"fd_{side}_probability"],
                                market_blend_probability=row.get(f"fd_{side}_blend"),
                                win_probability=row.get(f"fd_{side}_win_probability"),
                                composite_score=row.get(f"fd_{side}_composite"),
                                decision="PLAY" if active else "PASS", tier=tier, block_code=code,
                                reason=reason, result="", away_score="", home_score=""))
    return records


def update(rows, day, directory, *, now=None, fetch=None, legacy_path=LEGACY_LEDGER):
    now = now or datetime.now(ET)
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "history_log.csv"
    previous = []
    if path.exists():
        with path.open(newline="", encoding="utf-8") as handle:
            previous = list(csv.DictReader(handle))
    history = {(r["date"], r["game_id"], r["market"]): r for r in previous}
    for row in history.values():
        invalidate_bad_snapshot(row)
    for row in historical_rows(legacy_path):
        key = row["date"], row["game_id"], row["market"]
        history.setdefault(key, row)
    eligible = [r for r in rows if r.get("actual_total") is None
                and r["forecast_date_et"] >= day.isoformat()
                and (r["forecast_date_et"] == day.isoformat()
                     or instant(r["tip_et"]) <= now + timedelta(hours=72))]
    evaluated = [record for slate_day in sorted({r["forecast_date_et"] for r in eligible})
                 for record in decisions(eligible, date.fromisoformat(slate_day))]
    for row in evaluated:
        key = row["date"], row["game_id"], row["market"]
        if now < instant(row["start_et"]):
            history[key] = row
        else:
            previous = history.get(key)
            try:
                away = float(previous["away_proj"])
                home = float(previous["home_proj"])
                total = float(previous["total_proj"])
                valid_snapshot = (85 <= away <= 145 and 85 <= home <= 145 and 175 <= total <= 275
                                  and abs(away + home - total) <= .01)
            except (TypeError, ValueError, KeyError):
                valid_snapshot = False
            if valid_snapshot:
                continue
            row.update(decision="PASS", tier="PASS", block_code="NO_PRETIP_SNAPSHOT",
                       reason="No pre-tip snapshot; not eligible for grading",
                       main_line=None, buy_down_line=None, edge=None, odds=None,
                       four_factors_probability=None, market_blend_probability=None,
                       win_probability=None, composite_score=None, result="NO_PRETIP_SNAPSHOT")
            history[key] = row
    if fetch is None:
        from grade_nba import scoreboard
        fetch = scoreboard
    pending_days = sorted({r["date"] for r in history.values()
                           if r["date"] < now.astimezone(ET).date().isoformat()
                           and not r.get("result") and r.get("buy_down_line") not in ("", None)})
    for pending_day in pending_days:
        try:
            scores = fetch(pending_day)
        except (OSError, ValueError, KeyError, TypeError) as error:
            print(f"Unable to grade {pending_day}: {error}", file=sys.stderr)
            continue
        for row in history.values():
            if row["date"] != pending_day or row.get("result") or row.get("buy_down_line") in ("", None):
                continue
            score = scores.get(row["matchup"])
            if score is None:
                continue
            away, home, _ = score
            total, line = away + home, float(row["buy_down_line"])
            row["result"] = ("PUSH" if total == line else
                             "WIN" if (total > line) == (row["market"] == "Over") else "LOSS")
            row["away_score"], row["home_score"] = away, home
    result = sorted(history.values(), key=lambda r: (r["date"], r["start_et"], r["matchup"], r["market"]))
    exported = [dict(row, reason=clean_saved_injuries(row.get("reason") or "")) for row in result]
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(exported)
    keys = {(r["date"], r["game_id"], r["market"]) for r in evaluated}
    slate = [r for r in exported if (r["date"], r["game_id"], r["market"]) in keys]
    (directory / "daily_slate.json").write_text(json.dumps(slate, indent=2) + "\n", encoding="utf-8")
    return result
