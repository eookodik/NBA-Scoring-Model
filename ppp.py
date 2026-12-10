"""Walk-forward NBA Four Factors research model and paired benchmark audit."""

import argparse
from collections import defaultdict
from datetime import date
import json
from math import sqrt
from pathlib import Path
from statistics import mean, NormalDist, stdev

from collect import write_csv
from model import ET, grade, instant, number, read_csv, run

FACTORS = ("efg", "tov", "orb", "ftr")
MIN_CALIBRATION_GAMES = 30
OVER_SCREEN = .55
FOUR_FACTORS_WEIGHT = .60
STARTING_FACTORS = (.54, .13, .25, .24)
RATING_COLUMNS = ("baseline", "v1", "four_factors", "ensemble")
MARKET_COLUMNS = ("dk_open", "open_anchored", "open_ridge")
OPEN_WEIGHT = .75
WIDE_SPREAD = 1.25
DIVERGENCE_POINTS = 6
ANTI_STEAM_POINTS = -1.0
RIDGE_MIN_GAMES = 40
RIDGE_ALPHA = 25


def extract_boxes(games, path):
    """Build compact sourced inputs from final ESPN summaries cached by collect.py."""
    boxes = []
    for game in games:
        if not game["home_points"]:
            continue
        summary = json.loads((path / f"{game['game_id']}.json").read_bytes())
        finished = next(
            play["wallclock"] for play in reversed(summary["plays"])
            if play.get("text") == "End of Game" and play.get("wallclock")
        )
        teams = {team["homeAway"]: team for team in summary["boxscore"]["teams"]}
        stats = {
            side: {item["name"]: item["displayValue"] for item in team["statistics"]}
            for side, team in teams.items()
        }
        for side, other in (("away", "home"), ("home", "away")):
            team, opponent = stats[side], stats[other]
            fgm, fga = map(int, team["fieldGoalsMade-fieldGoalsAttempted"].split("-"))
            threes = int(team["threePointFieldGoalsMade-threePointFieldGoalsAttempted"].split("-")[0])
            ftm, fta = map(int, team["freeThrowsMade-freeThrowsAttempted"].split("-"))
            orb = int(team["offensiveRebounds"])
            drb = int(opponent["defensiveRebounds"])
            tov = int(team["totalTurnovers"])
            boxes.append(dict(game_id=game["game_id"], side=side, final_utc=finished, fgm=fgm, fga=fga,
                              threes=threes, ftm=ftm, fta=fta, orb=orb, opp_drb=drb, tov=tov))
    return boxes


def factors(row):
    fgm, fga, threes, ftm, fta, orb, drb, tov = (
        int(row[key]) for key in ("fgm", "fga", "threes", "ftm", "fta", "orb", "opp_drb", "tov")
    )
    estimated_possessions = fga + .44 * fta - orb + tov
    return ((fgm + .5 * threes) / fga, tov / estimated_possessions, orb / (orb + drb), fta / fga), ftm, fta


def shrunk_profile(observations, league):
    recent = list(reversed(observations[-7:]))
    weights = [.5 ** (lag / 3) for lag in range(len(recent))]
    profile = []
    for index, prior in enumerate(league):
        season = (sum(row[index] for row in observations) + 6 * prior) / (len(observations) + 6)
        ewma = (sum(w * row[index] for w, row in zip(weights, recent)) + 2 * prior) / (sum(weights) + 2)
        profile.append(.60 * season + .40 * ewma)
    return profile


def factor_ppp(profile, ft_pct):
    efg, tov, orb, ftr = profile
    # Translate eFG to an approximate FG percentage using a fixed three-point scoring uplift.
    fg_pct = efg - .06
    return (1 - tov) * (2 * efg + ft_pct * ftr) / (1 + .44 * ftr - orb * (1 - fg_pct))


def projected_score(attack, defense, league, ft_pct, league_ppp, pace, b2b, venue, adjustment, ot):
    # Each offense and opposing defense contributes its deviation from the league.
    matchup = tuple(
        center + .75 * (own - center + allowed - center)
        for own, allowed, center in zip(attack, defense, league)
    )
    ppp = league_ppp + factor_ppp(matchup, ft_pct) - factor_ppp(league, ft_pct) - .006 * b2b
    return ppp * pace + venue + adjustment + ot / 2, ppp, matchup


def probability(forecast, line, errors, *, spread_scale=1):
    if forecast is None or line is None or len(errors) < MIN_CALIBRATION_GAMES:
        return None
    spread = spread_scale * stdev(errors)
    if spread <= 0:
        return None
    return 1 - NormalDist(mean(errors), spread).cdf(line - forecast)


def fit_open_residual_ridge(observations):
    """Fit standardized predictors and an unpenalized intercept on prior games."""
    if len(observations) < RIDGE_MIN_GAMES:
        return None
    columns = list(zip(*(x for x, _ in observations)))
    centers = [mean(column) for column in columns]
    scales = [stdev(column) or 1 for column in columns]
    y_mean = mean(y for _, y in observations)
    z = [[(v - m) / scale for v, m, scale in zip(x, centers, scales)] for x, _ in observations]
    standardized = list(zip(*z))
    size = len(columns)
    gram = [[sum(x * y for x, y in zip(a, b)) + (RIDGE_ALPHA if i == j else 0)
             for j, b in enumerate(standardized)] for i, a in enumerate(standardized)]
    rhs = [sum(x * (y - y_mean) for x, (_, y) in zip(column, observations)) for column in standardized]

    # Cholesky factorization of the positive-definite ridge system.
    lower = [[0.] * size for _ in range(size)]
    for i in range(size):
        for j in range(i + 1):
            value = gram[i][j] - sum(lower[i][k] * lower[j][k] for k in range(j))
            lower[i][j] = sqrt(value) if i == j else value / lower[j][j]
    forward = [0.] * size
    weights = [0.] * size
    for i in range(size):
        forward[i] = (rhs[i] - sum(lower[i][j] * forward[j] for j in range(i))) / lower[i][i]
    for i in reversed(range(size)):
        weights[i] = (forward[i] - sum(lower[j][i] * weights[j] for j in range(i + 1, size))) / lower[i][i]
    return y_mean, centers, scales, weights


def ridge_residual(features, fit):
    intercept, centers, scales, weights = fit
    return intercept + sum(w * (x - m) / scale for x, m, scale, w in zip(features, centers, scales, weights))


def evaluate(games, boxes, overrides, benchmark_end):
    v1, _ = run(games, overrides, include_baseline_sides=True)
    reference = {row["game_id"]: row for row in v1}
    indexed_boxes = {(row["game_id"], row["side"]): row for row in boxes}
    if len(indexed_boxes) != len(boxes):
        raise ValueError("Duplicate Four Factors game/side input")
    history = defaultdict(list)
    league_observations, ot_history = [], []
    league_points = league_possessions = ftm_total = fta_total = 0
    errors = {key: [] for key in (*RATING_COLUMNS, *MARKET_COLUMNS)}
    ridge_training = []
    days = defaultdict(list)
    latest_final = None
    rows = []
    for game in sorted(games, key=lambda row: (instant(row["tip_utc"]), row["game_id"])):
        days[instant(game["tip_utc"]).astimezone(ET).date()].append(game)

    for day, daily in sorted(days.items()):
        cutoff = min(instant(game["tip_utc"]) for game in daily)
        if latest_final is not None and latest_final >= cutoff:
            raise ValueError(f"A prior-date final was unavailable at the {day} forecast cutoff")
        league = tuple(mean(row[index] for row in league_observations) for index in range(4)) if league_observations else STARTING_FACTORS
        league_ppp = league_points / league_possessions if league_possessions else 1.12
        ft_pct = ftm_total / fta_total if fta_total else .78
        ot = (sum(ot_history) + 30 * 1.2) / (len(ot_history) + 30)
        ridge_fit = fit_open_residual_ridge(ridge_training)
        day_results = []
        for game in daily:
            game_id = game["game_id"]
            base = reference[game_id]
            if base["variant"] != "Pace × efficiency":
                continue
            away, home = game["away"], game["home"]
            keys = (("away", away, home, -1.1), ("home", home, away, 1.1))
            side_results = {}
            for side, team, opponent, venue in keys:
                attack = shrunk_profile(history[team, "offense"], league)
                defense = shrunk_profile(history[opponent, "defense"], league)
                side_results[side] = projected_score(
                    attack, defense, league, ft_pct, league_ppp, base["pace"],
                    base[f"{side}_back_to_back"], 0 if game["neutral"] == "1" else venue,
                    base[f"{side}_adjustment"], ot,
                )
            af, hf = (side_results[s][0] for s in ("away", "home"))
            four = af + hf
            simple = base["efficiency_cross_check"]
            ensemble = FOUR_FACTORS_WEIGHT * four + (1 - FOUR_FACTORS_WEIGHT) * simple
            opening = base["archived_open"] if base["archived_book"] == "DraftKings" else None
            gap = four - opening if opening is not None else None
            anchored = OPEN_WEIGHT * opening + (1 - OPEN_WEIGHT) * four if opening is not None else None
            # A game total alone supplies no team split. Preserve the Four Factors margin.
            market_shift = (anchored - four) / 2 if anchored is not None else None
            close = base["archived_close"]
            move = close - opening if close is not None and opening is not None else None
            target = close - 3 if close is not None else None
            features = tuple(value - league[j] for side in ("away", "home")
                             for j, value in enumerate(side_results[side][2])) + (
                                 base["away_back_to_back"], base["home_back_to_back"],
                             )
            ridge = (opening + ridge_residual(features, ridge_fit)
                     if opening is not None and ridge_fit is not None else anchored)
            ridge_shift = (ridge - four) / 2 if ridge is not None else None
            actual = base["actual_total"]
            row = dict(game_id=game_id, tip_et=base["tip_et"], forecast_date_et=str(day),
                       stats_cutoff_utc=cutoff.isoformat(), away=away, home=home, away_actual=base["away_final"],
                       home_actual=base["home_final"], actual_total=actual, pace=base["pace"],
                       away_b2b=base["away_back_to_back"], home_b2b=base["home_back_to_back"],
                       injury_review=base["injury_review"], away_injury_adjustment=base["away_adjustment"],
                       home_injury_adjustment=base["home_adjustment"], v1_away=base["away_forecast"],
                       v1_home=base["home_forecast"], baseline_away=round(base["baseline_away"], 3),
                       baseline_home=round(base["baseline_home"], 3),
                       ensemble_away=round(FOUR_FACTORS_WEIGHT * af + (1 - FOUR_FACTORS_WEIGHT) * base["baseline_away"], 3),
                       ensemble_home=round(FOUR_FACTORS_WEIGHT * hf + (1 - FOUR_FACTORS_WEIGHT) * base["baseline_home"], 3),
                       four_factors_away=round(af, 3), four_factors_home=round(hf, 3),
                       away_ppp=round(side_results["away"][1], 4), home_ppp=round(side_results["home"][1], 4),
                       baseline=simple, v1=base["model_total"], four_factors=round(four, 3),
                       ensemble=round(ensemble, 3), archived_book=base["archived_book"],
                       close=close, buy_down_target=target, buy_down_result=grade(actual, target),
                       dk_open=opening, open_gap=round(gap, 3) if gap is not None else None,
                       open_divergence=abs(gap) > DIVERGENCE_POINTS if gap is not None else None,
                       open_anchored=round(anchored, 3) if anchored is not None else None,
                       open_anchored_away=round(af + market_shift, 3) if market_shift is not None else None,
                       open_anchored_home=round(hf + market_shift, 3) if market_shift is not None else None,
                       dk_move=move, anti_steam=move <= ANTI_STEAM_POINTS if move is not None else None,
                       open_ridge=round(ridge, 3) if ridge is not None else None,
                       open_ridge_away=round(af + ridge_shift, 3) if ridge_shift is not None else None,
                       open_ridge_home=round(hf + ridge_shift, 3) if ridge_shift is not None else None,
                       ridge_prior_games=len(ridge_training), ridge_fitted=ridge_fit is not None and opening is not None,
                       prior_open_calibration_games=len(errors["open_anchored"]),
                       prior_calibration_games=len(errors["ensemble"]))
            for side in ("away", "home"):
                for key, value in zip(FACTORS, side_results[side][2]):
                    row[f"{side}_matchup_{key}"] = round(value, 5)
            for key in (*RATING_COLUMNS, *MARKET_COLUMNS):
                row[f"{key}_probability"] = probability(row[key], target, errors[key])
            for key in ("four_factors", "open_anchored", "open_ridge"):
                row[f"{key}_wide_probability"] = probability(row[key], target, errors[key], spread_scale=WIDE_SPREAD)
            rows.append(row)
            day_results.append((row, features))

        for row, features in day_results:
            if row["actual_total"] is not None and day <= benchmark_end:
                if row["dk_open"] is not None:
                    ridge_training.append((features, row["actual_total"] - row["dk_open"]))
                for key, past_errors in errors.items():
                    if row[key] is not None:
                        past_errors.append(row["actual_total"] - row[key])
        for game in daily:
            if not game["home_points"]:
                continue
            away, home = game["away"], game["home"]
            for side, team, opponent in (("away", away, home), ("home", home, away)):
                raw = indexed_boxes[game["game_id"], side]
                finished = instant(raw["final_utc"])
                if finished <= instant(game["tip_utc"]):
                    raise ValueError(f"Invalid final timestamp for {game['game_id']}")
                latest_final = max(latest_final, finished) if latest_final else finished
                values, ftm, fta = factors(raw)
                history[team, "offense"].append(values)
                history[opponent, "defense"].append(values)
                league_observations.append(values)
                ftm_total += ftm
                fta_total += fta
            league_points += int(game["away_points"]) + int(game["home_points"])
            league_possessions += 2 * float(game["possessions"])
            ot_history.append(number(game, "ot_points") or 0)
    return rows


def review(rows, benchmark_end):
    benchmark = [row for row in rows if date.fromisoformat(row["tip_et"][:10]) <= benchmark_end
                 and row["actual_total"] is not None and row["close"] is not None]
    result = dict(games=len(benchmark), through=str(benchmark_end),
                  unconditional_buy_down_wlp=[sum(r["buy_down_result"] == k for r in benchmark) for k in "WLP"])
    result["mae"] = {
        key: mean(abs(r[key] - r["actual_total"]) for r in benchmark)
        for key in (*RATING_COLUMNS, "close")
    }
    result["team_score_mae"] = {
        key: mean(abs(r[f"{key}_{side}"] - r[f"{side}_actual"]) for r in benchmark for side in ("away", "home"))
        for key in RATING_COLUMNS
    }
    result["probabilities"] = {
        key: summarize_probabilities(benchmark, f"{key}_probability") for key in RATING_COLUMNS
    }
    result["market_followup"] = market_review(benchmark, rows, benchmark_end)
    result["anti_steam"] = steam_review(benchmark, rows, benchmark_end)
    return result


def summarize_probabilities(rows, probability_key):
    sample = [r for r in rows if r[probability_key] is not None and r["buy_down_result"] in {"W", "L"}]
    selected = [r for r in sample if r[probability_key] >= OVER_SCREEN]
    calibration = []
    for low, high in ((0, .45), (.45, .55), (.55, .65), (.65, 1.01)):
        group = [r for r in sample if low <= r[probability_key] < high]
        if group:
            calibration.append(dict(low=low, high=min(1, high), count=len(group),
                                    predicted=mean(r[probability_key] for r in group),
                                    hits=sum(r["buy_down_result"] == "W" for r in group),
                                    hit_rate=mean(r["buy_down_result"] == "W" for r in group)))
    return dict(
        games=len(sample), mean_forecast=mean(r[probability_key] for r in sample) if sample else None,
        hit_rate=mean(r["buy_down_result"] == "W" for r in sample) if sample else None,
        brier=mean((r[probability_key] - (r["buy_down_result"] == "W")) ** 2 for r in sample) if sample else None,
        selected_wl=[sum(r["buy_down_result"] == k for r in selected) for k in "WL"],
        calibration=calibration,
    )


def market_review(benchmark, rows, benchmark_end):
    paired = [r for r in benchmark if r["dk_open"] is not None]
    groups = {
        "all_paired": paired,
        "within_six": [r for r in paired if not r["open_divergence"]],
        "beyond_six": [r for r in paired if r["open_divergence"]],
    }
    specs = {
        "four_factors": "four_factors",
        "four_factors_wide": "four_factors",
        "dk_open": "dk_open",
        "open_anchored": "open_anchored",
        "open_anchored_wide": "open_anchored",
    }
    result = dict(open_weight=OPEN_WEIGHT, wide_spread_multiplier=WIDE_SPREAD, divergence_points=DIVERGENCE_POINTS,
                  missing_dk_open=len(benchmark) - len(paired), groups={})
    for label, group in groups.items():
        result["groups"][label] = dict(
            games=len(group), buy_down_wlp=[sum(r["buy_down_result"] == k for r in group) for k in "WLP"],
            close_mae=mean(abs(r["close"] - r["actual_total"]) for r in group) if group else None,
            models={
                key: dict(mae=mean(abs(r[forecast] - r["actual_total"]) for r in group) if group else None,
                          **summarize_probabilities(group, f"{key}_probability"))
                for key, forecast in specs.items()
            }
        )
    result["held_out_games"] = [
        {key: r[key] for key in (
            "game_id", "tip_et", "away", "home", "home_actual", "actual_total", "dk_open", "close",
            "open_gap", "open_divergence", "four_factors", "four_factors_home", "open_anchored",
            "open_anchored_home", "four_factors_probability", "four_factors_wide_probability",
            "open_anchored_probability", "open_anchored_wide_probability",
        )}
        for r in rows if date.fromisoformat(r["tip_et"][:10]) > benchmark_end
    ]
    return result


def steam_review(benchmark, rows, benchmark_end):
    paired = [r for r in benchmark if r["dk_move"] is not None]
    groups = {
        "unfiltered": paired,
        "allowed": [r for r in paired if not r["anti_steam"]],
        "blocked": [r for r in paired if r["anti_steam"]],
        "ridge_fitted_only": [r for r in paired if r["ridge_fitted"]],
    }
    specs = {
        f"{name}{suffix}": name
        for name in ("four_factors", "open_anchored", "open_ridge") for suffix in ("", "_wide")
    }
    result = dict(threshold=ANTI_STEAM_POINTS, ridge_alpha=RIDGE_ALPHA, ridge_min_games=RIDGE_MIN_GAMES, groups={})
    for label, sample in groups.items():
        result["groups"][label] = dict(
            games=len(sample),
            buy_down_wlp=[sum(r["buy_down_result"] == k for r in sample) for k in "WLP"],
            models={
                key: dict(mae=mean(abs(r[forecast] - r["actual_total"]) for r in sample) if sample else None,
                          **summarize_probabilities(sample, f"{key}_probability"))
                for key, forecast in specs.items()
            }
        )
    result["held_out_games"] = [
        {key: r[key] for key in (
            "game_id", "tip_et", "away", "home", "home_actual", "actual_total", "dk_open", "close", "buy_down_target",
            "dk_move", "anti_steam", "four_factors", "four_factors_home", "open_anchored", "open_anchored_home",
            "open_ridge", "open_ridge_home", "ridge_prior_games", "four_factors_wide_probability",
            "open_anchored_wide_probability", "open_ridge_wide_probability",
        )}
        for r in rows if date.fromisoformat(r["tip_et"][:10]) > benchmark_end
    ]
    return result


def use_holdout_market(games, benchmark_end, scenario):
    """Apply a user-supplied market scenario only to a held-out game."""
    game_id, opening, closing = scenario
    game = next((row for row in games if row["game_id"] == game_id), None)
    if game is None or instant(game["tip_utc"]).astimezone(ET).date() <= benchmark_end:
        raise ValueError("Market scenarios require a game after the benchmark end")
    if not (0 < float(opening) < 400 and 0 < float(closing) < 400):
        raise ValueError("Opening and closing totals must be numeric and between 0 and 400")
    game.update(archived_open=opening, archived_close=closing, archived_book="DraftKings")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--games", default="ppp_games.csv")
    parser.add_argument("--boxes", default="ppp_boxes.csv")
    parser.add_argument("--extract-from", type=Path, help="Extract boxes from ESPN summary cache")
    parser.add_argument("--slate", help="Optional V1-format slate with pre-tip injury review and point adjustments")
    parser.add_argument("--benchmark-end", type=date.fromisoformat, default=date(2026, 12, 7))
    parser.add_argument("--holdout-market", nargs=3, metavar=("GAME_ID", "OPEN", "CLOSE"),
                        help="Run an alternate market scenario against a held-out game")
    parser.add_argument("--out", type=Path, default=Path("reports/ppp"))
    args = parser.parse_args()
    games = read_csv(args.games)
    if args.holdout_market:
        use_holdout_market(games, args.benchmark_end, args.holdout_market)
    if args.extract_from:
        write_csv(args.boxes, extract_boxes(games, args.extract_from))
    boxes = read_csv(args.boxes)
    slate = {r["game_id"]: r for r in read_csv(args.slate)} if args.slate else {}
    rows = evaluate(games, boxes, slate, args.benchmark_end)
    args.out.mkdir(parents=True, exist_ok=True)
    write_csv(args.out / "walk_forward.csv", rows)
    (args.out / "metrics.json").write_text(json.dumps(review(rows, args.benchmark_end), indent=2) + "\n")


if __name__ == "__main__":
    main()
