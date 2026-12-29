"""Persist pre-tip market decisions and settle them against ESPN finals."""

import csv
from datetime import datetime
import json
import re
from pathlib import Path
import sys

from model import ET, instant
from slate_report import matchup_name

LEGACY_LEDGER = Path(__file__).resolve().parent / "data/nba_settled_log.csv"
FIELDS = ("game_id", "date", "start_et", "matchup", "market", "main_line",
          "buy_down_line", "away_proj", "home_proj", "total_proj", "edge",
          "odds", "four_factors_probability", "market_blend_probability", "win_probability",
          "decision", "tier", "block_code", "reason", "result",
          "away_score", "home_score")


def compact_reason(row, *, side=None, code=None, edge=None):
    """Keep Markdown reasons short while preserving the availability and edge signal."""
    parts = []
    team_names = {"ATL": "ATL", "BOS": "BOS", "BKN": "BKN", "CHA": "CHA", "CHI": "CHI",
                  "CLE": "CLE", "DAL": "DAL", "DEN": "DEN", "DET": "DET", "GS": "GS",
                  "HOU": "HOU", "IND": "IND", "LAC": "LAC", "LAL": "LAL", "MEM": "MEM",
                  "MIA": "MIA", "MIL": "MIL", "MIN": "MIN", "NO": "NOP", "NY": "NYK",
                  "OKC": "OKC", "ORL": "ORL", "PHI": "PHI", "PHX": "PHX", "POR": "POR",
                  "SAC": "SAC", "SA": "SAS", "TOR": "TOR", "UTAH": "UTA", "WSH": "WAS"}
    for status, field, label in (("Out", "out_players", "OUT"), ("Doubtful", "doubtful_players", "DOUBTFUL")):
        names, bench = [], 0
        for team_side in ("away", "home"):
            players = row.get(f"{team_side}_{field}") or []
            if isinstance(players, str):
                try:
                    players = json.loads(players)
                except json.JSONDecodeError:
                    players = []
            for player in players if isinstance(players, list) else []:
                if player.get("mpg", 0) >= 22:
                    names.append(player.get("name", ""))
                else:
                    bench += 1
            bench += row.get(f"{team_side}_bench_{field.removesuffix('_players')}_count", 0) or 0
        if not names and not bench:
            source = row.get("reason", "")
            details = re.findall(
                rf"(?:away|home) ([^;:]+): {status}, (\d+(?:\.\d+)?) MPG", source)
            names.extend(name for name, mpg in details if float(mpg) >= 22)
            bench += sum(float(mpg) < 22 for _, mpg in details)
        if names or bench:
            shown = names[:3]
            remaining = len(names) - len(shown)
            suffix = f", +{remaining} rotation" if remaining else ""
            suffix += f" (+{bench} bench)" if bench else ""
            parts.append(f"{label}: {', '.join(shown)}{suffix}".strip())
    for lost_side, opponent_side in (("away", "home"), ("home", "away")):
        points = row.get(f"{lost_side}_defense_collapse_points") or 0
        if points > 0:
            opponent = team_names.get(row.get(opponent_side, ""), row.get(opponent_side, "opponent"))
            parts.append(f"Def collapse boosts {opponent} (+{points:.1f})")
    if edge is None:
        edge = row.get("edge")
    if edge not in (None, ""):
        parts.append(f"{float(edge):+.1f} edge")
    fatigued = [team_names.get(row.get(s, ""), row.get(s, s)) for s in ("away", "home")
                if row.get(f"{s}_b2b")]
    if not fatigued and "B2B fatigue" in row.get("reason", ""):
        if re.search(r"away and home B2B fatigue", row["reason"]):
            fatigued = ["Away", "Home"]
        else:
            fatigued = re.findall(r"(?:away|home) B2B fatigue", row["reason"])
            fatigued = [entry.split()[0].title() for entry in fatigued]
    if fatigued:
        parts.append("B2B fatigue: " + ", ".join(fatigued))
    pace_delta = sum(row.get(f"{s}_pace_adjustment") or 0 for s in ("away", "home"))
    if pace_delta:
        parts.append(f"lineup pace {pace_delta:+.1f}")
    if not any("Def collapse" in part for part in parts):
        collapse = re.search(r"Def collapse boosts ([^(;]+) \(([+]?\d+(?:\.\d+)?)\)",
                             row.get("reason", ""))
        if collapse:
            parts.append(f"Def collapse boosts {collapse[1].strip()} ({float(collapse[2]):+.1f})")
    if not parts:
        reason = row.get("reason", "")
        reason = re.sub(r"(?:, )?(?:PTS/36 [\d.]+, )?estimated DRtg [\d.]+", "", reason)
        reason = re.sub(r"(?:, )?\d+(?:\.\d+)? MPG", "", reason)
        reason = re.sub(r"Injury Rates Incomplete; ?", "", reason)
        reason = re.sub(r";\s*;", ";", reason).strip(" ;")
        reason = re.sub(r"(?:away|home) [^;:]+: (?:Out|Doubtful), [^;]+", "", reason)
        reason = re.sub(r"edge [+-]?\d+(?:\.\d+)? pts", "", reason, flags=re.I)
        reason = re.sub(r"pace/defense boost [+-]?\d+(?:\.\d+)?", "", reason, flags=re.I)
        reason = re.sub(r";\s*;", ";", reason).strip(" ;")
        parts.append(reason or (code or "Availability data unavailable").replace("_", " ").title())
    result = "; ".join(parts)
    if len(result) > 176:
        result = result[:173].rsplit(" ", 1)[0] + "..."
    return result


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


def decisions(rows, day):
    records = []
    for row in rows:
        if row["forecast_date_et"] != day.isoformat():
            continue
        for side in ("over", "under"):
            target = row[f"fd_{side}_target"]
            tier = row[f"fd_{side}_rating"]
            guard = row.get("fd_over_guardrail_status", row["guardrail_status"]) if side == "over" else row["under_guardrail_status"]
            active = tier in {"TOP PRIORITY", "PLAY", "STRONG LEAN"}
            code = row.get("fd_over_block_code", "ANTI_STEAM") if side == "over" and guard != "PASS" else (
                row.get("fd_under_block_code", "GUARDRAIL" if guard == "BLOCKED" else "MARKET_UNAVAILABLE")
                if guard != "PASS" else "")
            reason_parts = []
            unavailable = []
            for team_side in ("away", "home"):
                for status in ("out", "doubtful"):
                    players = row.get(f"{team_side}_{status}_players") or []
                    if isinstance(players, str):
                        try:
                            players = json.loads(players)
                        except json.JSONDecodeError:
                            players = []
                    unavailable.extend(players if isinstance(players, list) else [])
            for status, label in (("Out", "OUT"), ("Doubtful", "DOUBTFUL")):
                players = [player for player in unavailable if player.get("status") == status]
                names = [player["name"] for player in players if player.get("mpg", 0) >= 22]
                bench = sum(player.get("mpg", 0) < 22 for player in players)
                bench += sum(row.get(f"{team_side}_bench_{status.lower()}_count", 0) or 0
                             for team_side in ("away", "home"))
                if names or bench:
                    suffix = f" (+{bench} bench)" if bench else ""
                    reason_parts.append(f"{label}: {', '.join(names[:4])}{suffix}")
            defense_points = sum(row.get(f"{team_side}_defense_collapse_points") or 0
                                 for team_side in ("away", "home"))
            if defense_points > 0:
                reason_parts.append(f"Def collapse boosts opponent (+{defense_points:.1f})")
            edge = None if target is None else (
                row["four_factors"] - target if side == "over" else target - row["four_factors"])
            if edge is not None:
                reason_parts.append(f"{edge:+.1f} edge")
            if not reason_parts:
                reason_parts.append(code.replace("_", " ").title() if code else
                                    "Unavailable market or calibration" if target is None or row[f"fd_{side}_probability"] is None else
                                    "Meets edge threshold" if active else "Below edge threshold")
            price = row.get(f"fd_api_alt_{side}_price")
            if row.get(f"fd_api_alt_{side}_line") != target:
                price = None
            b2b = [s for s in ("away", "home") if row.get(f"{s}_b2b")]
            if b2b:
                reason_parts.append("B2B fatigue: " + ", ".join(b2b))
            pace_delta = sum(row.get(f"{team_side}_pace_adjustment") or 0 for team_side in ("away", "home"))
            if pace_delta:
                reason_parts.append(f"lineup pace {pace_delta:+.1f}")
            elif row.get("pace_matchup_boost"):
                reason_parts.append(f"pace/matchup +{row['pace_matchup_boost']:.1f}")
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
                                away_proj=row["four_factors_away"], home_proj=row["four_factors_home"],
                                total_proj=row["four_factors"], edge=edge, odds=price,
                                four_factors_probability=row[f"fd_{side}_probability"],
                                market_blend_probability=row.get(f"fd_{side}_blend"),
                                win_probability=row[f"fd_{side}_probability"],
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
    for row in historical_rows(legacy_path):
        key = row["date"], row["game_id"], row["market"]
        history.setdefault(key, row)
    for row in decisions(rows, day):
        key = row["date"], row["game_id"], row["market"]
        if now < instant(row["start_et"]):
            history[key] = row
        elif key not in history:
            row.update(decision="PASS", tier="PASS", block_code="NO_PRETIP_SNAPSHOT",
                       reason="No pre-tip snapshot; not eligible for grading",
                       main_line=None, buy_down_line=None, edge=None, odds=None,
                       four_factors_probability=None, market_blend_probability=None,
                       win_probability=None, result="NO_PRETIP_SNAPSHOT")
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
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(result)
    today = [r for r in result if r["date"] == day.isoformat()]
    (directory / "daily_slate.json").write_text(json.dumps(today, indent=2) + "\n", encoding="utf-8")
    return result
