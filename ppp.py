"""Walk-forward NBA Four Factors research model and paired benchmark audit."""

import argparse
import csv
from collections import defaultdict
from datetime import date, timedelta
import json
from math import isfinite, sqrt
from pathlib import Path
from statistics import mean, NormalDist, stdev
import sys

from collect import write_csv
from live_inputs import heavy_starters, load_live_inputs
from odds_api import OddsClient, apply_alternates, apply_main, restore_verified_openers
from slate_report import composite_score, fanduel_totals, rating, write_slate
from model import ET, grade, instant, number, read_csv, run
from roi import (ALT_DEFAULT, compare, comparison_fields, historical_comparison, markdown_table,
                 paper_hit_rates, paper_markdown, save_live, select)

FACTORS = ("efg", "tov", "orb", "ftr")
MIN_CALIBRATION_GAMES = 30
OVER_SCREEN = .55
BLEND_SCREEN = .52
FOUR_FACTORS_WEIGHT = .60
STARTING_FACTORS = (.54, .13, .25, .24)
RATING_COLUMNS = ("baseline", "v1", "four_factors", "ensemble")
MARKET_COLUMNS = ("dk_open", "open_anchored", "open_ridge")
OPEN_WEIGHT = .75
WIDE_SPREAD = 1.25
DIVERGENCE_POINTS = 6
ANTI_STEAM_POINTS = -1.5
RIDGE_MIN_GAMES = 40
RIDGE_ALPHA = 25


def extract_boxes(games, path):
    """Build compact sourced inputs from final ESPN summaries cached by collect.py."""
    boxes = []
    for game in games:
        if not game["home_points"]:
            continue
        try:
            summary = json.loads((path / f"{game['game_id']}.json").read_bytes())
        except FileNotFoundError:
            print(f"Missing box cache for {game['game_id']}; skipping Four Factors history", file=sys.stderr)
            continue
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
            threes, three_attempts = map(int, team["threePointFieldGoalsMade-threePointFieldGoalsAttempted"].split("-"))
            ftm, fta = map(int, team["freeThrowsMade-freeThrowsAttempted"].split("-"))
            orb = int(team["offensiveRebounds"])
            drb = int(opponent["defensiveRebounds"])
            tov = int(team["totalTurnovers"])
            boxes.append(dict(game_id=game["game_id"], side=side, final_utc=finished, fgm=fgm, fga=fga,
                              threes=threes, three_attempts=three_attempts, ftm=ftm, fta=fta, orb=orb, opp_drb=drb, tov=tov))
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


def clamp_scores(away, home):
    away, home = (max(85., min(145., score)) for score in (away, home))
    target = max(175., min(275., away + home))
    delta = target - away - home
    away = max(85., min(145., away + delta / 2))
    home = target - away
    if not 85 <= home <= 145:
        home = max(85., min(145., home))
        away = target - home
    return away, home


def normal_probability(projection, target, side, spread=12):
    if projection is None or target is None:
        return None
    over = 1 - NormalDist(projection, spread).cdf(target)
    return over if side == "over" else 1 - over


def market_projection(model_total, current, opening):
    if current is None:
        return model_total
    return .75 * current + .25 * model_total


def scoring_spread(errors):
    """Shrink the observed residual variance toward the 12-point league prior."""
    n = len(errors)
    variance = stdev(errors) ** 2 if n >= 2 else 12 ** 2
    return sqrt((n * variance + 30 * 12 ** 2) / (n + 30))


def factor_ppp(profile, ft_pct):
    efg, tov, orb, ftr = profile
    # Translate eFG to an approximate FG percentage using a fixed three-point scoring uplift.
    fg_pct = efg - .06
    return (1 - tov) * (2 * efg + ft_pct * ftr) / (1 + .44 * ftr - orb * (1 - fg_pct))


def projected_score(attack, defense, league, ft_pct, league_ppp, pace, b2b, venue, adjustment, ot,
                    opponent_b2b=0):
    # Each offense and opposing defense contributes its deviation from the league.
    matchup = tuple(
        center + .75 * (own - center + allowed - center)
        for own, allowed, center in zip(attack, defense, league)
    )
    ppp = league_ppp + factor_ppp(matchup, ft_pct) - factor_ppp(league, ft_pct)
    return ppp * pace + venue + adjustment + ot / 2, ppp, matchup, 0.


def late_game_adjustment(away, home, ot):
    """Provisional Q4 scoring-rate scenario, relative to a flat regulation pace."""
    margin = abs(home - away)
    multiplier = .025 if margin <= 5 else -.04 if margin >= 10 else 0.
    return max(0., away + home - ot) / 4 * multiplier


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


def break_even(price):
    if price is None:
        return None
    if not isfinite(price) or price != int(price) or abs(price) < 100:
        raise ValueError(f"Invalid American odds: {price}")
    return (abs(price) if price < 0 else 100) / (abs(price) + 100)


def read_alt_quotes(path, games):
    tips = {r["game_id"]: instant(r["tip_utc"]) for r in games}
    quotes = {}
    for row in read_csv(path):
        key = row["game_id"]
        # A historical run may end before some independently recorded quotes.
        if key not in tips:
            continue
        if key in quotes or not row["source"].strip() or instant(row["captured_utc"]) >= tips[key]:
            raise ValueError(f"Duplicate, unsourced or post-tip alternate quote for {key}")
        line = number(row, "dk_alt_over_line")
        price = number(row, "dk_alt_over_price")
        stake = number(row, "placed_stake")
        if line is None or not 0 < line < 400 or price is None:
            raise ValueError(f"An exact alternate line and price are required for {key}")
        break_even(price)
        if stake is not None and (not isfinite(stake) or stake <= 0):
            raise ValueError(f"Invalid placed stake for {key}")
        quotes[key] = row
    return quotes


def win_and_push(forecast, line, errors):
    if line is None or not float(line).is_integer():
        return probability(forecast, line, errors, spread_scale=WIDE_SPREAD), 0.
    win = probability(forecast, line + .5, errors, spread_scale=WIDE_SPREAD)
    if win is None:
        return None, 0.
    return win, probability(forecast, line - .5, errors, spread_scale=WIDE_SPREAD) - win


def under_probability(forecast, line, errors, *, spread_scale=1):
    if line is None:
        return None
    cutoff = line - .5 if float(line).is_integer() else line
    over = probability(forecast, cutoff, errors, spread_scale=spread_scale)
    return 1 - over if over is not None else None


def over_guardrail(opening, current, target, forecast, away, home, pace, away_top=False, home_top=False):
    if current is None or target is None:
        return "UNAVAILABLE", "MARKET_UNAVAILABLE", False
    return "PASS", "", False


def matchup_boost(base, injury):
    mismatch_away = (base["away_top_offense"] and base["home_bottom_defense"]
                     and injury.get("away_creator_status") == "Active")
    mismatch_home = (base["home_top_offense"] and base["away_bottom_defense"]
                     and injury.get("home_creator_status") == "Active")
    if mismatch_away or mismatch_home:
        return (1.25 if mismatch_away and mismatch_home else 2.5 if mismatch_away else 0.,
                1.25 if mismatch_away and mismatch_home else 2.5 if mismatch_home else 0.)
    return (1., 1.) if base["both_top_pace"] else (0., 0.)


def blowout_block(home_spread, injury):
    if home_spread is None or abs(home_spread) < 14.5:
        return False
    underdog = "home" if home_spread > 0 else "away"
    return injury.get(f"{underdog}_creator_status") == "Out"


def market_log(game, base, four, errors, quote):
    actual = base["actual_total"]
    archived = base["archived_book"] == "DraftKings"
    opening = base["archived_open"] if archived else number(game, "dk_pregame_open")
    line = base["archived_close"] if archived else number(game, "dk_pregame_current")
    main_price = None if archived else number(game, "dk_pregame_main_over_price")
    line_type = ("ARCHIVED_CLOSE" if archived else "PREGAME_SNAPSHOT") if line is not None else None
    move = line - opening if line is not None and opening is not None else None
    buy_down = line - 3 if line is not None else None
    guardrail = "UNAVAILABLE" if line is None else "PASS"
    buy_low = False
    buy_up = line + 3 if line is not None else None
    under_guardrail = "UNAVAILABLE" if line is None else "PASS"
    blend = OPEN_WEIGHT * opening + (1 - OPEN_WEIGHT) * four if opening is not None else None
    alt_line, alt_price, stake = (number(quote, key) for key in ("dk_alt_over_line", "dk_alt_over_price", "placed_stake"))
    paper_alt_quote = alt_price if alt_line == buy_down else None
    paper_price = (paper_alt_quote if paper_alt_quote is not None else ALT_DEFAULT) if game.get("auto_pregame") and buy_down is not None else None
    alt_result = grade(actual, alt_line)
    alt_break_even = break_even(alt_price)
    ff_errors = errors["four_factors"]
    alt_win = probability(four, alt_line, ff_errors, spread_scale=WIDE_SPREAD)
    alt_comparison = alt_win
    if alt_win is not None and alt_line.is_integer():
        alt_win = probability(four, alt_line + .5, ff_errors, spread_scale=WIDE_SPREAD)
        alt_loss = 1 - probability(four, alt_line - .5, ff_errors, spread_scale=WIDE_SPREAD)
        alt_comparison = alt_win / (alt_win + alt_loss) if alt_win + alt_loss else None
    pnl = None
    if stake is not None and alt_result is not None:
        win_multiplier = 100 / abs(alt_price) if alt_price < 0 else alt_price / 100
        pnl = round(stake * {"W": win_multiplier, "L": -1, "P": 0}[alt_result], 2)
    main_win, main_push = win_and_push(four, line, ff_errors)
    buy_win, buy_push = win_and_push(four, buy_down, ff_errors)
    ff_under = under_probability(four, buy_up, ff_errors, spread_scale=WIDE_SPREAD)
    blend_under = under_probability(blend, buy_up, errors["open_anchored"])
    _, buy_up_push = win_and_push(four, buy_up, ff_errors)
    return dict(
        dk_under_buy_up=buy_up, under_guardrail_status=under_guardrail,
        ff_under_standard=under_probability(four, line, ff_errors, spread_scale=WIDE_SPREAD),
        ff_under_buy_up=ff_under, market_blend_under_buy_up=blend_under, under_buy_up_p_push=buy_up_push,
        under_paper_qualifies=select(ff_under, blend_under, under_guardrail, OVER_SCREEN, BLEND_SCREEN),
        roi_main_p_win=main_win, roi_main_p_push=main_push, roi_alt_p_win=buy_win, roi_alt_p_push=buy_push,
        dk_log_open=opening, dk_current_or_close=line, dk_line_type=line_type,
        dk_open_over_price=None if archived else number(game, "dk_pregame_open_over_price"),
        dk_open_under_price=None if archived else number(game, "dk_pregame_open_under_price"),
        dk_open_source=("ESPN DraftKings archive" if archived else game.get("dk_pregame_open_source", "ESPN DraftKings opener")) if opening is not None else None,
        dk_main_market_source=game.get("source") if archived else (game.get("dk_pregame_market_source") or "ESPN DraftKings scoreboard") if line is not None else None,
        dk_main_captured_utc=None if archived else game.get("dk_pregame_capture_utc"),
        dk_line_delta=move, guardrail_status=guardrail, buy_low_over=buy_low, dk_log_buy_down=buy_down,
        dk_main_over_price=main_price, dk_main_break_even=break_even(main_price),
        ff_over_standard=probability(four, line, ff_errors, spread_scale=WIDE_SPREAD),
        ff_over_buy_down=probability(four, buy_down, ff_errors, spread_scale=WIDE_SPREAD),
        market_blend_total=round(blend, 3) if blend is not None else None,
        market_blend_over_standard=probability(blend, line, errors["open_anchored"]),
        market_blend_over_buy_down=probability(blend, buy_down, errors["open_anchored"]),
        dk_actual_alt_line=alt_line, dk_actual_alt_price=alt_price, dk_alt_break_even=alt_break_even,
        dk_paper_alt_line=buy_down if paper_price is not None else None, dk_paper_alt_price=paper_price,
        dk_paper_alt_price_source=("VERIFIED_DK" if paper_alt_quote is not None else "ASSUMED_-170")
        if paper_price is not None else None,
        dk_alt_capture_utc=quote.get("captured_utc"), dk_alt_source=quote.get("source"),
        ff_over_actual_alt=alt_win, ff_over_actual_alt_given_no_push=alt_comparison,
        ff_alt_edge_vs_break_even=alt_comparison - alt_break_even if alt_comparison is not None and alt_break_even is not None else None,
        dk_actual_alt_result=alt_result, placed_stake=stake, settled_profit=pnl,
    )


def evaluate(games, boxes, overrides, benchmark_end, *, quotes=None, rolling_calibration=False, workload=None):
    quotes = quotes or {}
    v1, _ = run(games, overrides, include_baseline_sides=True, workload=workload)
    reference = {row["game_id"]: row for row in v1}
    indexed_boxes = {(row["game_id"], row["side"]): row for row in boxes}
    if len(indexed_boxes) != len(boxes):
        raise ValueError("Duplicate Four Factors game/side input")
    history = defaultdict(list)
    team_profiles = defaultdict(list)
    league_observations, ot_history = [], []
    three_rates = []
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
        league_pace = mean(row[2] for values in team_profiles.values() for row in values) if team_profiles else 100.
        league_three = mean(three_rates) if three_rates else .40
        prior = (league_ppp * 100, league_ppp * 100, league_pace, league[0], league_three,
                 league[3], league[1], league[2], league[0], league_three, league[3], league[1], league[2])
        profiles = {team: shrunk_profile(values, prior) for team, values in team_profiles.items()}
        ft_pct = ftm_total / fta_total if fta_total else .78
        ot = (sum(ot_history) + 30 * 1.2) / (len(ot_history) + 30)
        ridge_fit = fit_open_residual_ridge(ridge_training)
        day_results = []
        for game in daily:
            game_id = game["game_id"]
            base = reference[game_id]
            fallback = base["variant"] != "Pace × efficiency"
            override = overrides.get(game_id, {})
            away, home = game["away"], game["home"]
            keys = (("away", away, home, -1.1), ("home", home, away, 1.1))
            own_profiles = {team: profiles.get(team, list(prior)) for team in (away, home)}
            pace = (own_profiles[away][2] + own_profiles[home][2]) / 2
            pace += ((number(override, "away_pace_adjustment") or 0)
                     + (number(override, "home_pace_adjustment") or 0)) / 2
            pace = max(85., min(115., pace))
            side_results = {}
            for side, team, opponent, venue in keys:
                own, opposing = own_profiles[team], own_profiles[opponent]
                attack = (own[3], own[6], own[7], own[5])
                defense = (opposing[8], opposing[11], opposing[12], opposing[10])
                matchup = tuple(center + .5 * (a - center + d - center)
                                for a, d, center in zip(attack, defense, league))
                factor_delta = .20 * (factor_ppp(matchup, ft_pct) - factor_ppp(league, ft_pct))
                three_delta = 4 * (own[4] + opposing[9] - 2 * league_three)
                other = "home" if side == "away" else "away"
                defense_fatigue = (.8 if other == "home" else 1.5) * base[f"{other}_back_to_back"]
                ppp = (own[0] + opposing[1]) / 200 + factor_delta
                score = (ppp * pace + three_delta + (0 if game["neutral"] == "1" else venue)
                         + base[f"{side}_adjustment"] + base[f"{side}_fatigue_adjustment"]
                         + defense_fatigue + ot / 2)
                side_results[side] = (score, ppp, matchup, defense_fatigue)
            af, hf = (side_results[s][0] for s in ("away", "home"))
            late_adjustment = 0.
            pace_boost = 0.
            af, hf = clamp_scores(af, hf)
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
                       home_actual=base["home_final"], actual_total=actual, pace=pace,
                       away_b2b=base["away_back_to_back"], home_b2b=base["home_back_to_back"],
                       away_rest_tag=base["away_rest_tag"], home_rest_tag=base["home_rest_tag"],
                       away_heavy_starters=base["away_heavy_starters"], home_heavy_starters=base["home_heavy_starters"],
                       away_fatigue_adjustment=base["away_fatigue_adjustment"],
                       home_fatigue_adjustment=base["home_fatigue_adjustment"],
                       injury_review=base["injury_review"], injury_source=base["injury_source"],
                       injury_review_utc=base["injury_review_utc"], injury_auto_status=game.get("injury_auto_status"),
                       injury_adjusted="Yes" if base["away_adjustment"] or base["home_adjustment"] else "No",
                       away_injury_adjustment=base["away_adjustment"],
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
            row["forecast_variant"] = base["variant"]
            row["home_spread"] = number(game, "home_spread")
            row["away_creator_status"] = override.get("away_creator_status", "Unknown")
            row["home_creator_status"] = override.get("home_creator_status", "Unknown")
            for side in ("away", "home"):
                for field in ("defense_collapse_points", "pace_adjustment", "team_drtg", "team_pace",
                              "out_players", "doubtful_players", "questionable_players",
                              "bench_out_count", "bench_doubtful_count"):
                    row[f"{side}_{field}"] = override.get(f"{side}_{field}")
                if str(override.get(f"{side}_defense_collapse_verified")).lower() not in {"true", "1"}:
                    row[f"{side}_defense_collapse_points"] = 0
            def uncertain_players(team_side, status):
                players = override.get(f"{team_side}_{status}_players") or []
                return json.loads(players) if isinstance(players, str) else players

            for team_side in ("away", "home"):
                for status in ("doubtful", "questionable"):
                    row[f"{team_side}_{status}_players"] = uncertain_players(team_side, status)
            uncertainty = sum(
                (1. if status == "doubtful" else .5) * min(player["mpg"] / 36, 1)
                for team_side in ("away", "home") for status in ("doubtful", "questionable")
                for player in row[f"{team_side}_{status}_players"])
            for side, other in (("away", "home"), ("home", "away")):
                row[f"{side}_replacement_offset"] = number(override, f"{side}_replacement_offset")
                row[f"{side}_injury_gross"] = number(override, f"{side}_injury_gross")
                row[f"{side}_replacement_status"] = override.get(f"{side}_replacement_status", "Unavailable")
                row[f"{side}_replacement_detail"] = override.get(f"{side}_replacement_detail", "")
                # The rested bump is not a B2B effect.
                row[f"{side}_b2b_offense"] = base[f"{side}_fatigue_adjustment"]
                row[f"{side}_b2b_defense"] = side_results[other][3]
            row["late_game_adjustment"] = late_adjustment
            row["late_game_script"] = ("close" if abs(hf - af) <= 5 else
                                       "blowout" if abs(hf - af) >= 10 else "neutral")
            for side in ("away", "home"):
                for key, value in zip(FACTORS, side_results[side][2]):
                    row[f"{side}_matchup_{key}"] = round(value, 5)
            for key in (*RATING_COLUMNS, *MARKET_COLUMNS):
                row[f"{key}_probability"] = probability(row[key], target, errors[key])
            for key in ("four_factors", "open_anchored", "open_ridge"):
                row[f"{key}_wide_probability"] = probability(row[key], target, errors[key], spread_scale=WIDE_SPREAD)
            row.update(market_log(game, base, four, errors, quotes.get(game_id, {})))
            dk_guard, dk_code, dk_buy_low = over_guardrail(
                row["dk_log_open"], row["dk_current_or_close"], row["dk_log_buy_down"],
                four, af, hf, base["pace"], base["away_top_offense"], base["home_top_offense"])
            row.update(guardrail_status=dk_guard, over_block_code=dk_code, buy_low_over=dk_buy_low)
            fd = number(game, "report_fd_total")
            dk = number(game, "dk_api_current")
            if dk is None:
                dk = number(game, "dk_pregame_current")
            def quoted_sides(prefix, line):
                if line is None:
                    return 0
                return sum(number(game, f"{prefix}_api_alt_{side}_line") == line + offset
                           and number(game, f"{prefix}_api_alt_{side}_price") is not None
                           for side, offset in (("over", -3), ("under", 3)))
            book = ("dk" if dk is not None and
                    (fd is None or quoted_sides("dk", dk) > quoted_sides("fd", fd)) else "fd")
            current = fd if book == "fd" else dk
            opening = (number(game, "fd_tracked_open") if book == "fd"
                       else number(game, "dk_pregame_open"))
            final_total = market_projection(four, current, opening)
            if current is None:
                final_away, final_home = af, hf
            else:
                # The market split uses the pre-injury margin, so one team's
                # offensive absence cannot be transferred to its opponent.
                margin = (af - base["away_adjustment"]) - (hf - base["home_adjustment"])
                final_away = .25 * af + .75 * (current + margin) / 2
                final_home = .25 * hf + .75 * (current - margin) / 2
            row.update(fd_total=current, market_book=book, model_total=four,
                       market_blend_total=final_total,
                       market_open=opening, market_move=current - opening if current is not None and opening is not None else None,
                       league_pace=league_pace,
                       four_factors_away=round(final_away, 3), four_factors_home=round(final_home, 3),
                       four_factors=round(final_total, 3),
                       fd_over_guardrail_status="PASS" if current is not None else "UNAVAILABLE",
                       fd_over_block_code="", fd_under_block_code="", fd_buy_low_over=False,
                       under_guardrail_status="PASS" if current is not None else "UNAVAILABLE")
            row["pace_matchup_boost"] = pace_boost
            for field in ("fd_tracked_open", "fd_tracked_open_over_price", "fd_tracked_open_under_price", "fd_tracked_open_source"):
                row[field] = game.get(field)
            row["fd_market_source"] = ("FanDuel" if book == "fd" else "DraftKings") if current is not None else None
            for prefix in ("dk", "fd"):
                for field in ("api_current", "api_over_price", "api_under_price", "api_observed_utc",
                              "first_observed", "first_over_price", "first_under_price", "first_observed_utc",
                              "api_alt_over_line", "api_alt_over_price", "api_alt_over_observed_utc",
                              "api_alt_under_line", "api_alt_under_price", "api_alt_under_observed_utc"):
                    row[f"{prefix}_{field}"] = game.get(f"{prefix}_{field}")
            for side, offset in (("over", -3), ("under", 3)):
                target = current + offset if current is not None else None
                price = number(game, f"{book}_api_alt_{side}_price")
                if number(game, f"{book}_api_alt_{side}_line") != target:
                    price = None
                if book == "dk" and side == "over" and price is None and number(quotes.get(game_id, {}), "dk_alt_over_line") == target:
                    price = number(quotes.get(game_id, {}), "dk_alt_over_price")
                spread = scoring_spread(errors["open_anchored"])
                primary = normal_probability(four, target, side, spread)
                market_chance = normal_probability(final_total, target, side, spread)
                win = market_chance
                edge = (win - break_even(price)) * 100 if win is not None and price is not None else None
                score = composite_score(final_total, target, win, spread, four, current,
                                        pace, league_pace, row["market_move"], price, side, uncertainty)
                row.update({f"fd_{side}_target": target, f"fd_{side}_probability": primary,
                            f"fd_{side}_blend": market_chance, f"fd_{side}_win_probability": win,
                            f"fd_{side}_edge": edge, f"fd_{side}_price": price,
                            f"fd_{side}_composite": score, f"fd_{side}_rating": rating(score)})
            qualifies = select(row["ff_over_buy_down"], row["market_blend_over_buy_down"],
                               row["guardrail_status"], OVER_SCREEN, BLEND_SCREEN)
            row.update(comparison_fields(row, qualifies))
            rows.append(row)
            if not fallback:
                day_results.append((row, features))

        for row, features in day_results:
            if row["actual_total"] is not None and (day <= benchmark_end or rolling_calibration):
                if row["dk_open"] is not None:
                    ridge_training.append((features, row["actual_total"] - row["dk_open"]))
                for key, past_errors in errors.items():
                    if row[key] is not None:
                        past_errors.append(row["actual_total"] - row[key])
        for game in daily:
            if not game["home_points"]:
                continue
            if (any((game["game_id"], side) not in indexed_boxes for side in ("away", "home"))
                    or not number(game, "possessions")):
                print(f"Incomplete Four Factors inputs for {game['game_id']}; skipping game history",
                      file=sys.stderr)
                continue
            away, home = game["away"], game["home"]
            box_values = {}
            for side, team, opponent in (("away", away, home), ("home", home, away)):
                raw = indexed_boxes[game["game_id"], side]
                finished = instant(raw["final_utc"])
                if finished <= instant(game["tip_utc"]):
                    raise ValueError(f"Invalid final timestamp for {game['game_id']}")
                latest_final = max(latest_final, finished) if latest_final else finished
                values, ftm, fta = factors(raw)
                attempts = number(raw, "three_attempts")
                three_rate = attempts / int(raw["fga"]) if attempts is not None else league_three
                if attempts is not None:
                    three_rates.append(three_rate)
                box_values[side] = (values, three_rate)
                history[team, "offense"].append(values)
                history[opponent, "defense"].append(values)
                league_observations.append(values)
                ftm_total += ftm
                fta_total += fta
            possessions = number(game, "possessions")
            period_count = int(game["periods"])
            game_pace = possessions * 48 / (48 + 5 * (period_count - 4))
            for side, team, other_side, opponent in (("away", away, "home", home), ("home", home, "away", away)):
                own, own_three = box_values[side]
                allowed, allowed_three = box_values[other_side]
                opponent_profile = profiles.get(opponent, prior)
                own_rate = 100 * float(game[f"{side}_points"]) / possessions
                allowed_rate = 100 * float(game[f"{other_side}_points"]) / possessions
                off = (own[0], own_three, own[3], own[1], own[2])
                defense = (allowed[0], allowed_three, allowed[3], allowed[1], allowed[2])
                factors_prior = (league[0], league_three, league[3], league[1], league[2])
                adjusted_off = tuple(x - (opp - center)
                                     for x, opp, center in zip(off, opponent_profile[8:13], factors_prior))
                adjusted_def = tuple(x - (opp - center)
                                     for x, opp, center in zip(defense, opponent_profile[3:8], factors_prior))
                team_profiles[team].append((own_rate - (opponent_profile[1] - prior[1]),
                                            allowed_rate - (opponent_profile[0] - prior[0]),
                                            game_pace, *adjusted_off, *adjusted_def))
            league_points += int(game["away_points"]) + int(game["home_points"])
            league_possessions += 2 * float(game["possessions"])
            ot_history.append(number(game, "ot_points") or 0)
    return rows


def review(rows, benchmark_end):
    benchmark = [row for row in rows if date.fromisoformat(row["tip_et"][:10]) <= benchmark_end
                 and row["actual_total"] is not None and row["close"] is not None
                 and row["forecast_variant"] == "Pace × efficiency"]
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
    result["combined_filter"] = combined_review(benchmark)
    result["actual_dk_alt_roi"] = actual_alt_roi(rows)
    result["roi_backtest_comparison"] = historical_comparison(benchmark)
    return result


def combined_review(benchmark):
    valid = [r for r in benchmark if r["anti_steam"] is False and r["four_factors_wide_probability"] is not None
             and r["buy_down_result"] in {"W", "L"}]
    result = dict(four_factors_threshold=OVER_SCREEN, blend_threshold=BLEND_SCREEN, cases={})
    for label, blend_key in (
        ("guardrail_only", None),
        ("combined", "open_anchored_probability"),
        ("combined_wide_blend_sensitivity", "open_anchored_wide_probability"),
    ):
        eligible = valid if blend_key is None else [r for r in valid if r[blend_key] is not None and r[blend_key] >= BLEND_SCREEN]
        selected = [r for r in eligible if r["four_factors_wide_probability"] >= OVER_SCREEN]
        scored = summarize_probabilities(eligible, "four_factors_wide_probability")
        result["cases"][label] = dict(
            eligible=scored["games"], eligible_brier=scored["brier"],
            picks=len(selected), selected_wl=scored["selected_wl"],
            selected_brier=mean((r["four_factors_wide_probability"] - (r["buy_down_result"] == "W")) ** 2
                                for r in selected) if selected else None,
        )
    return result


def actual_alt_roi(rows):
    settled = [r for r in rows if r["settled_profit"] is not None]
    stake = sum(r["placed_stake"] for r in settled)
    pnl = round(sum(r["settled_profit"] for r in settled), 2)
    return dict(priced_quotes=sum(r["dk_actual_alt_price"] is not None for r in rows),
                settled_wagers=len(settled), settled_stake=stake, settled_profit=pnl,
                realized_roi=pnl / stake if stake else None)


def write_daily_log(path, rows, log_date):
    fields = ("game_id", "tip_et", "away", "home", "actual_total", "four_factors", "ff_over_standard", "ff_over_buy_down",
              "market_blend_total", "market_blend_over_standard", "market_blend_over_buy_down",
              "dk_log_open", "dk_current_or_close", "dk_line_type", "dk_main_market_source", "dk_main_captured_utc",
              "dk_line_delta", "guardrail_status", "dk_log_buy_down", "dk_main_over_price", "dk_main_break_even",
              "dk_actual_alt_line", "dk_actual_alt_price", "dk_alt_break_even", "dk_alt_capture_utc", "dk_alt_source",
              "ff_over_actual_alt", "ff_over_actual_alt_given_no_push", "ff_alt_edge_vs_break_even",
              "dk_actual_alt_result", "placed_stake", "settled_profit", "roi_qualifies", "injury_adjusted",
              "injury_review", "injury_source", "injury_review_utc", "injury_auto_status",
              "away_injury_adjustment", "home_injury_adjustment",
              "away_injury_gross", "home_injury_gross", "away_replacement_offset", "home_replacement_offset",
              "away_replacement_status", "home_replacement_status", "away_replacement_detail", "home_replacement_detail",
              "away_b2b_offense", "home_b2b_offense", "away_b2b_defense", "home_b2b_defense",
              "late_game_adjustment", "late_game_script",
              "forecast_variant", "pace_matchup_boost", "home_spread", "away_creator_status",
              "home_creator_status", "over_block_code", "fd_over_block_code",
              "away_rest_tag", "home_rest_tag", "away_heavy_starters", "home_heavy_starters",
              "away_fatigue_adjustment", "home_fatigue_adjustment",
              "dk_paper_alt_line", "dk_paper_alt_price", "dk_paper_alt_price_source",
              "dk_under_buy_up", "under_guardrail_status", "ff_under_standard", "ff_under_buy_up",
              "market_blend_under_buy_up", "under_paper_qualifies",
              "roi_main_price", "roi_main_price_source", "roi_main_break_even", "roi_main_ev",
              "roi_alt_price", "roi_alt_price_source", "roi_alt_break_even", "roi_alt_ev")
    fields += ("fd_total", "fd_market_source", "dk_open_source", "dk_open_over_price", "dk_open_under_price",
               "fd_tracked_open", "fd_tracked_open_over_price", "fd_tracked_open_under_price", "fd_tracked_open_source")
    fields += tuple(f"{prefix}_{field}" for prefix in ("dk", "fd") for field in (
        "api_current", "api_over_price", "api_under_price", "api_observed_utc",
        "first_observed", "first_over_price", "first_under_price", "first_observed_utc",
        "api_alt_over_line", "api_alt_over_price", "api_alt_over_observed_utc",
        "api_alt_under_line", "api_alt_under_price", "api_alt_under_observed_utc",
    ))
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=fields, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(r for r in rows if r["forecast_date_et"] == log_date.isoformat())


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
    parser.add_argument("--dk-alt-quotes", type=Path, help="Source and price log for observed DraftKings alternate Overs")
    parser.add_argument("--log-date", type=date.fromisoformat, help="Eastern date for the daily market log")
    parser.add_argument("--roi-ledger", type=Path, help="Prior live ROI tracking snapshot, if available")
    parser.add_argument("--live-roi", action="store_true", help="Write the live tracker using --log-date")
    parser.add_argument("--fanduel-report", action="store_true", help="Write full slate from current FanDuel totals")
    parser.add_argument("--odds-api", action="store_true", help="Use live NBA totals from The Odds API")
    parser.add_argument("--prior-dk-reports", type=Path, help="Earlier reports for verified opening totals")
    parser.add_argument("--odds-state", type=Path, help="Prior first-observed odds snapshot")
    parser.add_argument("--auto-pregame", action="store_true", help="Refresh today's ESPN injuries and odds before tip")
    parser.add_argument("--pregame-cache", type=Path, default=Path("cache"))
    parser.add_argument("--rolling-calibration", action="store_true", help="Include earlier post-benchmark finals in daily forecasts")
    parser.add_argument("--out", type=Path, default=Path("reports/ppp"))
    args = parser.parse_args()
    games = read_csv(args.games)
    if args.holdout_market:
        use_holdout_market(games, args.benchmark_end, args.holdout_market)
    if args.extract_from:
        extracted = extract_boxes(games, args.extract_from)
        if extracted:
            write_csv(args.boxes, extracted)
        else:
            with Path(args.boxes).open("w", newline="", encoding="utf-8") as handle:
                csv.writer(handle).writerow(("game_id", "side", "final_utc", "fgm", "fga",
                                             "threes", "three_attempts", "ftm", "fta", "orb", "opp_drb", "tov"))
    boxes = read_csv(args.boxes)
    slate = {r["game_id"]: r for r in read_csv(args.slate)} if args.slate else {}
    manual_quotes = read_alt_quotes(args.dk_alt_quotes, games) if args.dk_alt_quotes else {}
    quotes = manual_quotes
    allow_new_picks = True
    from datetime import datetime
    client = OddsClient()
    odds_state = {}
    matched_odds = {}
    previous_odds = {}
    if args.odds_api and args.odds_state and args.odds_state.exists():
        previous_odds = json.loads(args.odds_state.read_text())
    if args.auto_pregame:
        if args.log_date is None:
            parser.error("--auto-pregame requires --log-date")
        allow_new_picks = False
        if args.log_date == datetime.now(ET).date():
            for offset in range(4):
                auto_slate, auto_quotes, in_window = load_live_inputs(
                    games, args.pregame_cache, args.log_date + timedelta(days=offset))
                slate = auto_slate | slate
                quotes = auto_quotes | quotes
                if offset == 0:
                    allow_new_picks = in_window
    if args.fanduel_report:
        if args.log_date is None:
            parser.error("--fanduel-report requires --log-date")
        for offset in range(4):
            fd_opening = {}
            totals = fanduel_totals(games, args.log_date + timedelta(days=offset), opening_quotes=fd_opening)
            for game in games:
                if game["game_id"] in totals:
                    game["report_fd_total"] = totals[game["game_id"]]
                game.update(fd_opening.get(game["game_id"], {}))
    if args.odds_api and args.log_date == datetime.now(ET).date():
        if previous_odds.get("date") == args.log_date.isoformat():
            odds_state = previous_odds["games"]
        for offset in range(4):
            day = args.log_date + timedelta(days=offset)
            if not any(not game["home_points"] and instant(game["tip_utc"]) > datetime.now(ET)
                       and instant(game["tip_utc"]).astimezone(ET).date() == day for game in games):
                continue
            restore_verified_openers(games, odds_state, day, args.prior_dk_reports)
            matched_odds.update(apply_main(games, client.totals(day), day, odds_state))
            for key, (game, _) in matched_odds.items():
                if (key not in manual_quotes and key in quotes and game.get("dk_api_current") is not None
                        and number(quotes[key], "dk_alt_over_line") != game["dk_api_current"] - 3):
                    quotes.pop(key)
    rows = evaluate(games, boxes, slate, args.benchmark_end, quotes=quotes, rolling_calibration=args.rolling_calibration,
                    workload=heavy_starters(games, args.pregame_cache))
    if args.odds_api and args.auto_pregame and matched_odds:
        candidates = [r["game_id"] for r in rows if r["game_id"] in matched_odds]
        if candidates and client.can_spend():
            auto_api_quotes = apply_alternates(client, matched_odds, candidates)
            quotes = quotes | auto_api_quotes | manual_quotes
            rows = evaluate(games, boxes, slate, args.benchmark_end, quotes=quotes,
                            rolling_calibration=args.rolling_calibration,
                            workload=heavy_starters(games, args.pregame_cache))
    args.out.mkdir(parents=True, exist_ok=True)
    if args.odds_api and args.log_date is not None:
        state_to_save = ({"date": args.log_date.isoformat(), "games": odds_state}
                         if args.log_date == datetime.now(ET).date() else previous_odds)
        (args.out / "nba_odds_state.json").write_text(json.dumps(state_to_save, indent=2) + "\n")
    write_csv(args.out / "walk_forward.csv", rows)
    if args.log_date:
        write_daily_log(args.out / "daily_market_log.csv", rows, args.log_date)
    if args.fanduel_report:
        from slate_tracking import update
        history = update(rows, args.log_date, Path("results"))
        write_slate(args.out / "daily_slate.md", rows, args.log_date, history=history)
    metrics = review(rows, args.benchmark_end)
    if args.odds_api:
        metrics["odds_api"] = client.summary()
    if args.live_roi:
        if args.log_date is None:
            parser.error("--live-roi requires --log-date")
        over_ledger = save_live(args.out / "roi_live_ledger.csv", args.roi_ledger, rows, args.log_date, allow_new=allow_new_picks)
        under_prior = args.roi_ledger.with_name("under_live_ledger.csv") if args.roi_ledger else None
        under_ledger = save_live(args.out / "under_live_ledger.csv", under_prior, rows, args.log_date, under=True, allow_new=allow_new_picks)
        live = compare(over_ledger)
        paper_over, paper_under = paper_hit_rates(over_ledger), paper_hit_rates(under_ledger, under=True)
        priced_paper = compare([dict(r, alt_price=r.get("alt_paper_price") or r.get("alt_price")) for r in over_ledger])
        metrics["roi_live_comparison"] = live
        metrics["roi_live_assumed_price_comparison"] = priced_paper
        metrics["paper_hit_rates"] = dict(over=paper_over, under=paper_under)
        notes = (
            "Live results use one paper unit at the first qualifying pre-tip main quote. "
            "A missing main price uses −110. Only a verified price at the frozen alternate target "
            "enters verified alternate settlement. The separate paper-price table can use assumed −170. "
            "The earlier settled-wager audit tracks actual stakes separately.\n"
        )
        (args.out / "roi_summary.md").write_text(
            markdown_table("Live ROI comparison", live) + "\n" + notes + "\n"
            + markdown_table("Live paper-price comparison (alternate −170 when assumed)", priced_paper) + "\n"
            + paper_markdown(paper_over, paper_under) + "\n"
            + markdown_table("262-game backtest at fixed prices (−110 main / −170 buy-down)",
                             metrics["roi_backtest_comparison"]),
            encoding="utf-8",
        )
    (args.out / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n")


if __name__ == "__main__":
    main()
