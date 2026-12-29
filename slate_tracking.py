"""Persist pre-tip market decisions and settle them against ESPN finals."""

import csv
from datetime import datetime
import json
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
            reason = ("[BUY_LOW_OVER] " if side == "over" and row.get("fd_buy_low_over") else "")
            reason += (code.replace("_", " ").title() if code else
                       "Unavailable market or calibration" if target is None or row[f"fd_{side}_probability"] is None else
                       "Qualified" if active else "Below selection threshold")
            source = row.get("injury_source") or ""
            availability = [part.strip() for part in source.split("|")
                            if any(f": {status}" in part for status in ("Out", "Doubtful", "Questionable"))]
            if availability:
                reason += "; " + "; ".join(availability)
            price = row.get(f"fd_api_alt_{side}_price")
            if row.get(f"fd_api_alt_{side}_line") != target:
                price = None
            edge = None if target is None else (
                row["four_factors"] - target if side == "over" else target - row["four_factors"])
            if edge is not None:
                reason += f"; edge {edge:+.1f} pts"
            b2b = [s for s in ("away", "home") if row.get(f"{s}_b2b")]
            if b2b:
                reason += "; " + " and ".join(b2b) + " B2B fatigue"
            if row.get("pace_matchup_boost"):
                reason += f"; pace/defense boost +{row['pace_matchup_boost']:.1f}"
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
