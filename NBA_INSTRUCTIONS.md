# NBA model instructions

This repository and its output cover NBA game totals. The college basketball, NHL, and NFL models have their own repositories and rules.

## Retrieve today's picks

For **NBA picks** or an unqualified **Picks tonight**, read [today's NBA report](results/README.md) on `main`. Use Eastern time to verify the slate date and label the timestamp and snapshot type. Show the PLAY and STRONG LEAN shortlist, full slate, and suggested parlays in the published order. If the date is stale or today's report is pending, say so. This retrieval reads the published report and uses its existing ratings and parlays.

## Forecast and market rules

- **Primary model.** The recency-weighted Four Factors forecast uses eFG%, turnovers per estimated possession, offensive rebound rate, and free-throw attempt rate for each offense and its opposing defense. Team profiles weight season-to-date rates 60% and a seven-game exponential average 40%, with a three-game half-life. The season and recent estimates shrink toward earlier league rates with six and two games of prior weight, respectively. Matchup rates apply 75% of the sum of team offense and opponent-defense deviations from league average.
- **Scoring and time.** Four Factors adjust expected points per possession, with a 0.006 PPP back-to-back deduction. The model combines that with estimated pace, venue, expected overtime, and available injury deductions. Training and error estimation use earlier completed dates.
- **Primary probability.** Use the earlier residual mean and a normal distribution with the earlier residual standard deviation widened by **25%**. Require at least 30 prior residuals. The model probabilities are estimates.
- **Market cross-check.** The blend total is **75% verified DraftKings open + 25% raw Four Factors total**. Its probability uses its own earlier residuals at the original spread. A first-observed market quote is tracked separately and cannot replace a missing verified DraftKings opener.
- **FanDuel report targets.** Use the current FanDuel main total. Over target is **main −3** and paper Under is **main +3**. Report Four Factors and blend probabilities at the same target. The Odds API supplies current quotes when available, with the public board as FanDuel fallback and ESPN as DraftKings fallback. Show actual alternate prices only when the reported book offers the exact displayed line. Assumed −170 remains in the separate paper-price ledger.
- **Anti-steam guardrail.** Let `move = DraftKings current − DraftKings verified open`. Overs are blocked at **move ≤ −1.0**. Unders are blocked at **move ≥ +1.0**. A missing open or current line leaves the guardrail unavailable.
- **Under divergence guardrail.** Block a paper Under if the raw Four Factors total is **more than 6.0 points below** the current DraftKings total. Exactly 6.0 passes this check; without a current DraftKings total the Under guardrail is unavailable.
- **ESPN injuries.** Match current pre-tip Out and Doubtful listings to ESPN athlete IDs and season points and minutes from earlier final box scores. For an Out player deduct **1.0** point at 20+ PPG, **0.5** at 14 to under 20, and zero below 14. Doubtful receives half the tier deduction. Skip a deduction if the player is confirmed to have missed at least four of the team's last seven completed games; missing or incomplete player boxes are unknown, not assumed absences. Cap automatic deductions at **2.5 points per team**. A player with no earlier player box history gets no inferred deduction. Optional timestamped manual overrides take precedence and are not subject to the automatic cap.

## Rating tiers

Both directions require a passing guardrail and available model probabilities. The base screen is **Four Factors ≥55% and blend ≥52%**. Apply the first matching row:

| Tier | Over | Under (paper) |
|---|---|---|
| PLAY | Base screen and Four Factors ≥63% | Base screen and both probabilities ≥60% |
| STRONG LEAN | Base screen and Four Factors ≥57% | Base screen and Four Factors ≥57% |
| LEAN | Remaining base-screen qualifier | Remaining base-screen qualifier, or Four Factors ≥50% and blend ≥52% |
| PASS | All other cases | All other cases |

Under ratings are **paper only**, including paper PLAY and STRONG LEAN; no Under appears in the active shortlist or a parlay. Maintain this restriction until a review confirms at least **30 settled, non-push tracked Under games** with a hit rate of **63% or higher** at the tracked +3 alternate; meeting the threshold does not automatically activate Unders. The rating display and DraftKings paper ledger serve different thresholds and books. The report uses FanDuel targets. The DraftKings ledger uses its own main and alternate targets and the base screen.

## Daily publication and parlays

The workflow checks for the first tip every 15 minutes during the published Eastern-time polling hours. It targets 30–45 minutes before tip and accepts 20–45 minutes to allow for queue delay. An earlier same-day run can publish an early preview, and a pre-tip run replaces it. Completed or historical reruns do not overwrite today's published pregame report. The same run publishes `daily_market_log.csv` in the NBA-Model-Reports artifact.

The grading workflow runs at 8:15 AM Eastern, accounting for daylight saving time. Run `python3 grade_nba.py` from a full-history checkout to rebuild [the performance report](results/NBA_PERFORMANCE.md) and `data/nba_settled_log.csv` from published pre-tip reports and ESPN final scores. The latest pre-tip snapshot replaces earlier ratings, including PASS; both qualifying sides of a game share one ledger row and are counted separately. Missing or non-final ESPN games remain pending. A scoreboard fetch failure stops the run without publishing a partial report.

Generate up to **two** paper parlays using only **Over PLAY** or **Over STRONG LEAN** legs from the report. Every ticket has exactly two legs, with distinct games. Rank by the product of the individual Four Factors probabilities under an independence assumption. The second ticket uses distinct games from the first when enough qualify. If fewer than two distinct games qualify, report no parlay. Check listed alternate availability before use.
