"""Walk-forward NBA totals and an optional FanDuel slate. Python 3.10+."""
import argparse
from collections import defaultdict
import csv
from datetime import date, datetime
import json
from math import floor, isfinite, sqrt
from pathlib import Path
from statistics import mean
from zoneinfo import ZoneInfo

from collect import write_csv

ET = ZoneInfo("America/New_York")
VERSION = "NBA V1.0"


def bounded(value, low, high):
    if not isfinite(value):
        raise ValueError(f"Non-finite projection input: {value}")
    return max(low, min(high, value))


def bounded_scores(away, home):
    away, home = bounded(away, 85., 145.), bounded(home, 85., 145.)
    total = away + home
    correction = (175. - total) / 2 if total < 175. else (275. - total) / 2 if total > 275. else 0.
    return away + correction, home + correction


def read_csv(path):
    with Path(path).open(encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


def number(row, key):
    value = row.get(key)
    return float(value) if value not in (None, "") else None


def instant(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError(f"Timestamp must include timezone: {value}")
    return stamp


def blend(values, baseline, prior_weight=6):
    return (sum(values) + prior_weight * baseline) / (len(values) + prior_weight)


def grade(actual, threshold):
    if actual is None or threshold is None:
        return None
    return "W" if actual > threshold else "L" if actual < threshold else "P"


HOME_B2B_PENALTY, ROAD_B2B_PENALTY = -2.0, -3.0
RESTED_BUMP = 1.0
HEAVY_STARTER_PENALTY = -1.5
HEAVY_STARTER_MINUTES, HEAVY_STARTER_COUNT = 36, 2


def rest_days(rows, day):
    """Full days off since the last game; 0 is a back-to-back."""
    return (day - rows[-1]["date"]).days - 1 if rows else None


def rest_tag(days, road):
    if days is None:
        return "—"
    return ("Road B2B" if road else "B2B") if days == 0 else "1d" if days == 1 else "2d+"


def fatigue(away_days, home_days, away_heavy=0, home_heavy=0):
    """Per-side point adjustments for rest, travel and prior-night starter workload."""
    away = home = 0.0
    if away_days == 0:
        away += ROAD_B2B_PENALTY
        if away_heavy >= HEAVY_STARTER_COUNT:
            away += HEAVY_STARTER_PENALTY
    if home_days == 0:
        home += HOME_B2B_PENALTY
        if home_heavy >= HEAVY_STARTER_COUNT:
            home += HEAVY_STARTER_PENALTY
    if away_days is not None and home_days is not None and min(away_days, home_days) >= 2:
        away += RESTED_BUMP / 2
        home += RESTED_BUMP / 2
    return away, home


def forecast(game, history, baseline, injury, include_baseline_sides=False, workload=None):
    league_ppg, league_eff, league_pace, league_ot = baseline
    home_history, away_history = history[game["home"]], history[game["away"]]
    tip = instant(game["tip_utc"]).astimezone(ET)
    home_b2b, away_b2b = [
        bool(rows and (tip.date() - rows[-1]["date"]).days == 1)
        for rows in (home_history, away_history)
    ]
    home_rest, away_rest = (rest_days(rows, tip.date()) for rows in (home_history, away_history))
    # Heavy minutes only matter on a turnaround, so ignore them at any other rest level.
    workload = workload or {}
    away_heavy = workload.get((game["game_id"], "away"), 0) if away_rest == 0 else 0
    home_heavy = workload.get((game["game_id"], "home"), 0) if home_rest == 0 else 0
    away_fatigue, home_fatigue = fatigue(away_rest, home_rest, away_heavy, home_heavy)
    score_prior = mean([league_ppg, 112.0])
    home_off, away_off = [blend([r["scored"] for r in rows[-18:]], score_prior) for rows in (home_history, away_history)]
    home_def, away_def = [blend([r["allowed"] for r in rows[-18:]], score_prior) for rows in (home_history, away_history)]
    home_shift = 0 if game["neutral"] == "1" else 1.1
    # Scenario inputs are net scoring effects, in points, from documented pregame review.
    home_adjust = number(injury, "home_points_adj") or 0
    away_adjust = number(injury, "away_points_adj") or 0
    def box_profile(rows):
        box = [r for r in rows if r["pace"] is not None][-20:]
        settings = (("ortg", league_eff), ("drtg", league_eff), ("pace", league_pace))
        profile = []
        for key, prior in settings:
            season = blend([r[key] for r in box], prior)
            recent = mean(r[key] for r in box[-6:]) if box else season
            weight = .20 * min(1, len(box) / 10)
            profile.append((1-weight)*season + weight*recent)
        return len(box), *profile

    home_n, home_o, home_d, home_pace = box_profile(home_history)
    away_n, away_o, away_d, away_pace = box_profile(away_history)
    profiles = {team: box_profile(team_history) for team, team_history in history.items()}
    qualified = {team: profile for team, profile in profiles.items() if profile[0] >= 5}
    ranks_ready = len(qualified) >= 30
    offense_rank = {team: rank for rank, (team, _) in enumerate(
        sorted(qualified.items(), key=lambda item: (-item[1][1], item[0])), 1)}
    defense_rank = {team: rank for rank, (team, _) in enumerate(
        sorted(qualified.items(), key=lambda item: (-item[1][2], item[0])), 1)}
    pace_rank = {team: rank for rank, (team, _) in enumerate(
        sorted(qualified.items(), key=lambda item: (-item[1][3], item[0])), 1)}
    pace = (home_pace + away_pace)/2
    pace_delta = ((number(injury, "home_pace_adjustment") or 0)
                  + (number(injury, "away_pace_adjustment") or 0)) / 2
    away_defense_impact = number(injury, "away_defense_collapse_points")
    if away_defense_impact is None:
        away_defense_impact = (number(injury, "away_defense_adj_per100") or 0) * pace / 100
    home_defense_impact = number(injury, "home_defense_collapse_points")
    if home_defense_impact is None:
        home_defense_impact = (number(injury, "home_defense_adj_per100") or 0) * pace / 100
    home_eff = league_eff + .75 * (home_o - league_eff + away_d - league_eff)
    away_eff = league_eff + .75 * (away_o - league_eff + home_d - league_eff)
    home_adjust = bounded(home_adjust + away_defense_impact + pace_delta * home_eff / 100, -12., 12.)
    away_adjust = bounded(away_adjust + home_defense_impact + pace_delta * away_eff / 100, -12., 12.)
    cross_home = (home_off + away_def)/2 + home_shift + home_adjust + home_fatigue - .6 * home_b2b
    cross_away = (away_off + home_def)/2 - home_shift + away_adjust + away_fatigue - .6 * away_b2b
    cross_away, cross_home = bounded_scores(cross_away, cross_home)
    if min(home_n, away_n) >= 5:
        home = pace*home_eff/100 + home_shift + home_adjust + home_fatigue - .6*home_b2b + league_ot/2
        away = pace*away_eff/100 - home_shift + away_adjust + away_fatigue - .6*away_b2b + league_ot/2
        variant = "Pace × efficiency"
    else:
        home, away = cross_home, cross_away
        variant = "Score fallback"
    away, home = bounded_scores(away, home)
    baseline_sides = dict(baseline_away=cross_away, baseline_home=cross_home) if include_baseline_sides else {}
    return dict(**baseline_sides, version=VERSION, input_cutoff_et=f"{tip.date()} 00:00 ET", variant=variant,
                prior_away_games=len(away_history), prior_home_games=len(home_history),
                prior_away_boxes=away_n, prior_home_boxes=home_n, away_back_to_back=int(away_b2b),
                home_back_to_back=int(home_b2b),
                away_rest_days=away_rest, home_rest_days=home_rest,
                away_rest_tag=rest_tag(away_rest, True), home_rest_tag=rest_tag(home_rest, False),
                away_heavy_starters=away_heavy, home_heavy_starters=home_heavy,
                away_fatigue_adjustment=away_fatigue, home_fatigue_adjustment=home_fatigue,
                away_adjustment=away_adjust, home_adjustment=home_adjust,
                injury_review=injury.get("injury_review") or "Unavailable",
                injury_review_utc=injury.get("injury_review_utc"), injury_source=injury.get("injury_source"),
                away_top_offense=ranks_ready and offense_rank.get(game["away"], 31) <= 8,
                home_top_offense=ranks_ready and offense_rank.get(game["home"], 31) <= 8,
                away_bottom_defense=ranks_ready and defense_rank.get(game["away"], 31) <= 8,
                home_bottom_defense=ranks_ready and defense_rank.get(game["home"], 31) <= 8,
                both_top_pace=ranks_ready and all(pace_rank.get(team, 31) <= 10
                                                  for team in (game["away"], game["home"])),
                pace=round(pace, 2), away_forecast=round(away, 2), home_forecast=round(home, 2),
                model_total=round(home + away, 2), model_minus_3=round(home + away - 3, 2),
                efficiency_cross_check=round(cross_home + cross_away, 2),
                model_home_margin=round(home-away, 2), mismatch_flag=int(abs(home-away) >= 10))


def odds_fields(game, projection, line, actual):
    main, alt = (number(line, key) for key in ("fanduel_total", "fanduel_verified_alt"))
    opening, closing = (number(line, key) for key in ("fanduel_open", "fanduel_close"))
    target = None if main is None else main - 3
    lower = None if target is None else floor(target - .5) + .5
    upper = None if target is None else lower + (target != lower)
    edge = min(projection["model_total"], projection["efficiency_cross_check"]) - alt if alt is not None else None
    status, reason = "PASS", "FanDuel main total and verified alternate required"
    if edge is not None and main is not None:
        if projection["variant"] != "Pace × efficiency":
            reason = "Fewer than five prior box scores for at least one team"
        elif projection["injury_review"] not in ("Clear", "Adjusted"):
            reason = "Material player availability review pending"
        elif alt > upper:
            reason = "Verified alternate above the nearest upper half-point"
        elif edge >= 5:
            status, reason = "PLAY", "Both forecasts at least five points above verified alternate"
        elif edge >= 3:
            status, reason = "STRONG LEAN", "Both forecasts at least three points above verified alternate"
        elif edge >= 0 or max(projection["model_total"], projection["efficiency_cross_check"]) - alt >= 3:
            status, reason = "LEAN", "Marginal edge or forecast disagreement"
        else:
            reason = "Insufficient projection edge"
        if projection["mismatch_flag"] and status == "PLAY":
            status, reason = "STRONG LEAN", "Projected 10+ point margin caps rating"
    arc_open, arc_close = (number(game, key) for key in ("archived_open", "archived_close"))
    return dict(archived_book=game["archived_book"], archived_open=arc_open, archived_close=arc_close,
                archived_close_minus_3=None if arc_close is None else arc_close-3,
                archived_open_grade=grade(actual, arc_open), archived_close_grade=grade(actual, arc_close),
                archived_close_minus_3_grade=grade(actual, None if arc_close is None else arc_close-3),
                fanduel_total=main, fanduel_minus_3=target, lower_half_point=lower, upper_half_point=upper,
                fanduel_open=opening, fanduel_close=closing, fanduel_verified_alt=alt,
                fanduel_alt_price=number(line, "fanduel_alt_price"), fanduel_capture_utc=line.get("fanduel_capture_utc"),
                fanduel_source=line.get("fanduel_source"), fanduel_total_grade=grade(actual, main),
                fanduel_minus_3_grade=grade(actual, target), fanduel_alt_grade=grade(actual, alt),
                edge_both_vs_verified_alt=None if edge is None else round(edge, 2), status=status, reason=reason)


def run(games, slate, *, include_baseline_sides=False, workload=None):
    history = defaultdict(list)
    totals, ratings, paces, overtime = [], [], [], []
    by_day = defaultdict(list)
    for game in sorted(games, key=lambda row: (instant(row["tip_utc"]), row["game_id"])):
        tip = instant(game["tip_utc"]).astimezone(ET)
        by_day[tip.date()].append(game)
    output, slate_output = [], []
    for day, daily in sorted(by_day.items()):
        baseline = (blend(totals, 112, 30), blend(ratings, 112, 30), blend(paces, 99, 30),
                    blend(overtime, 1.2, 30))
        for game in daily:
            override = slate.get(game["game_id"], {})
            tip = instant(game["tip_utc"])
            for timestamp, source, required in (
                ("injury_review_utc", "injury_source",
                 any(override.get(k) for k in ("injury_review", "away_points_adj", "home_points_adj"))),
                ("fanduel_capture_utc", "fanduel_source",
                 any(override.get(k) for k in ("fanduel_total", "fanduel_verified_alt", "fanduel_open", "fanduel_close"))),
            ):
                if required and (not override.get(timestamp) or not override.get(source) or instant(override[timestamp]) >= tip):
                    raise ValueError(f"{game['game_id']} needs a source and pre-tip {timestamp}")
            away, home = (number(game, key) for key in ("away_points", "home_points"))
            actual = None if away is None or home is None else away+home
            pred = forecast(game, history, baseline, override, include_baseline_sides, workload)
            row = dict(game_id=game["game_id"], tip_et=tip.astimezone(ET).isoformat(timespec="minutes"),
                       away=game["away"], home=game["home"], **pred,
                       **odds_fields(game, pred, override, actual), away_final=away, home_final=home,
                       actual_total=actual, actual_reg_second_half=(int(game["away_2h"])+int(game["home_2h"])) if actual is not None else None,
                       actual_margin_end_q3=number(game,"margin_q3"), overtime_periods=(int(game["periods"])-4) if actual is not None else None,
                       model_error=None if actual is None else round(pred["model_total"]-actual, 2),
                       cross_check_error=None if actual is None else round(pred["efficiency_cross_check"]-actual, 2),
                       model_minus_3_grade=grade(actual, pred["model_minus_3"]), box_status=game["box_status"], source=game["source"])
            output.append(row)
            if override:
                slate_output.append((int(override["slate_order"]), row))
        # Update only after all games on this Eastern calendar date were forecast.
        for game in daily:
            if not game["home_points"]:
                continue
            home, away = (int(game[key]) for key in ("home_points", "away_points"))
            poss = number(game, "possessions")
            periods = int(game["periods"])
            pace = poss*48/(48+5*(periods-4)) if poss else None
            totals.extend([home, away])
            overtime.append(number(game, "ot_points") or 0)
            for side, scored, allowed in (("home", home, away), ("away", away, home)):
                ortg, drtg = (100*scored/poss, 100*allowed/poss) if poss else (None, None)
                history[game[side]].append(dict(date=day, scored=scored, allowed=allowed,
                                                pace=pace, ortg=ortg, drtg=drtg))
                if poss:
                    ratings.append(ortg)
                    paces.append(pace)
    return output, [row for _, row in sorted(slate_output, key=lambda item: item[0])]


def metrics(ledger):
    completed = [r for r in ledger if r["actual_total"] is not None]
    ready = [r for r in completed if r["variant"] == "Pace × efficiency"]
    result = {"finals": len(completed), "box_scores": sum(r["box_status"] == "Complete" for r in completed)}
    for label, sample in (
        ("all_finals", completed), ("efficiency_ready", ready),
        ("december_1_onward", [r for r in ready if r["tip_et"][:10] >= "2026-12-01"]),
        ("projected_margin_at_least_10", [r for r in ready if r["mismatch_flag"]]),
        ("projected_margin_below_10", [r for r in ready if not r["mismatch_flag"]]),
        ("actual_q3_margin_at_least_15", [r for r in ready if r["actual_margin_end_q3"] >= 15]),
        ("actual_q3_margin_below_15", [r for r in ready if r["actual_margin_end_q3"] < 15]),
    ):
        paired = [r for r in sample if r["archived_close"] is not None]
        graded = [r["archived_close_minus_3_grade"] for r in paired]
        result[label] = dict(games=len(sample), archived_close_games=len(paired),
                             archived_close_books=sorted({r["archived_book"] for r in paired if r["archived_book"]}),
                             archived_close_minus_3_wlp=[graded.count(k) for k in "WLP"],
                             archived_close_wlp=[sum(r["archived_close_grade"] == k for r in paired) for k in "WLP"])
        if sample:
            result[label].update(model_mae=round(mean(abs(r["model_error"]) for r in sample), 3),
                                 model_bias=round(mean(r["model_error"] for r in sample), 3),
                                 model_rmse=round(sqrt(mean(r["model_error"]**2 for r in sample)), 3),
                                 second_half_mean=round(mean(r["actual_reg_second_half"] for r in sample), 3))
        if paired:
            result[label].update(paired_market_mae=round(mean(abs(r["archived_close"]-r["actual_total"]) for r in paired), 3),
                                 paired_model_mae=round(mean(abs(r["model_error"]) for r in paired), 3),
                                 paired_cross_check_mae=round(mean(abs(r["cross_check_error"]) for r in paired), 3))
    return result


def report(slate):
    """Rank by the weaker model edge, but display every section in screenshot order."""
    qualifying = [r for r in slate if r["status"] in ("PLAY", "STRONG LEAN")]
    ordered = sorted(qualifying, key=lambda r: (r["status"] != "PLAY", -r["edge_both_vs_verified_alt"]))
    ranks = {r["game_id"]: i+1 for i, r in enumerate(ordered)}
    lines = ["# NBA totals slate", "", "## Full slate", "",
             "| Tip ET | Matchup | Model | Model −3 | FanDuel | FD −3 | Lower / upper half-point | Cross-check | Verified over | Status |",
             "|---|---|---:|---:|---:|---:|---:|---:|---:|---|"]
    for r in slate:
        cells = [r["tip_et"][11:16], f"{r['away']} @ {r['home']}"] + [
            r[k] for k in ("model_total","model_minus_3","fanduel_total","fanduel_minus_3")]
        half = r["lower_half_point"]
        upper = r["upper_half_point"]
        cells.append(None if half is None else f"{half:g}" if half == upper else f"{half:g} / {upper:g}")
        cells.extend(r[k] for k in ("efficiency_cross_check","fanduel_verified_alt","status"))
        lines.append("| " + " | ".join("—" if v is None else str(v) for v in cells) + " |")
    lines.extend(["", "## Individual plays and strong leans", ""])
    for r in qualifying:
        stars = "★★★★" if r["status"] == "PLAY" else "★★★"
        lines.append(f"- #{ranks[r['game_id']]} {stars} {r['away']} @ {r['home']} Over {r['fanduel_verified_alt']:g} — {r['reason']}.")
    if not qualifying:
        lines.append("No qualifying individual plays.")
    lines.extend(["", "## Over-only parlays", ""])
    eligible = [r for r in ordered if not r["mismatch_flag"]]
    if len(eligible) < 4:
        lines.append("Fewer than four distinct qualifying legs without a projected mismatch.")
    else:
        ticket_count = max(1, (len(eligible)+7)//8)
        for i in range(ticket_count):
            ids = {r["game_id"] for r in eligible[i::ticket_count]}
            legs = [f"{r['away']} @ {r['home']} O{r['fanduel_verified_alt']:g}" for r in slate if r["game_id"] in ids]
            lines.append(f"- Ticket {i+1} — " + " + ".join(legs))
    return "\n".join(lines) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--games", default="games.csv")
    parser.add_argument("--slate")
    parser.add_argument("--out", type=Path, default=Path("reports"))
    args = parser.parse_args()
    games = read_csv(args.games)
    slate_rows = read_csv(args.slate) if args.slate else []
    slate = {row["game_id"]: row for row in slate_rows}
    ids = {row["game_id"] for row in games}
    if len(ids) != len(games) or len(slate) != len(slate_rows) or set(slate) - ids:
        raise ValueError("Duplicate game IDs or unmatched slate game IDs")
    orders = [int(row["slate_order"]) for row in slate_rows]
    if len(orders) != len(set(orders)):
        raise ValueError("Slate order must be unique")
    ledger, slate_output = run(games, slate)
    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "walk_forward.csv", ledger)
    (args.out / "metrics.json").write_text(json.dumps(metrics(ledger), indent=2) + "\n")
    if slate_output:
        if len({row["tip_et"][:10] for row in slate_output}) != 1:
            raise ValueError("A slate must cover one Eastern calendar date")
        write_csv(args.out / "slate.csv", slate_output)
        (args.out / "slate.md").write_text(report(slate_output), encoding="utf-8")


if __name__ == "__main__":
    main()
