# NBA model instructions

This repository and its output cover NBA game totals. The college basketball, NHL, and NFL models have their own repositories and rules.

## Retrieve today's picks

For **NBA picks** or an unqualified **Picks tonight**, read [today's NBA report](results/README.md) on `main`. Use Eastern time to verify the slate date and label the timestamp and snapshot type. Show the PLAY tiers, full slate, and suggested parlays in the published order. If the date is stale or today's report is pending, say so. This retrieval reads the published report and uses its existing ratings and parlays.

## Forecast and market rules

- **Primary model.** The recency-weighted Four Factors forecast uses eFG%, turnovers per estimated possession, offensive rebound rate, and free-throw attempt rate for each offense and its opposing defense. Team profiles weight season-to-date rates 60% and a seven-game exponential average 40%, with a three-game half-life. The season and recent estimates shrink toward earlier league rates with six and two games of prior weight, respectively. Matchup rates average the offensive and opposing defensive deviations from league average; the existing model applies a 0.20 Four Factors PPP adjustment alongside ratings and pace.
- **Projection.** The final total is 75% current same-book market and 25% raw Four Factors; steam does not alter it. The team split uses the pre-injury margin so a missing scorer does not reduce the opponent's projection.
- **Probability and targets.** Over target is main −3 and Under target is main +3. Normal-distribution variance is shrunk toward a 12-point standard-deviation prior. Win % uses the final market-anchored projection. Exact alternate prices are shown only when verified at the displayed line.
- **Injuries.** OUT rotation absences receive estimated replacement scoring adjustments unless already absent at least four of the last seven games. Defensive-collapse boosts require a verified anchor and a recent appearance; missing boxes are not treated as absences. Negative injury-driven lineup pace is not applied to both teams. Questionable and Doubtful players are flagged rather than assumed OUT.
- **Movement and vig.** Same-book movement and alternate price affect the composite proportionally, never as independent vetoes. A missing verified opener is neutral; a missing alternate price uses a neutral −110 scoring prior and the rating is indicative, not a verified offer.
- **Daily report.** The dashboard shows Over totals with projections, prices, blended win probability, composite, tier, and concise reasons. The structured ledger retains both Over and Under decisions. Historical decisions remain frozen, including historical LEAN ratings that were logged as PASS; legacy injury reasons are normalized for readable exports.

The replacement and defensive impact estimates are provisional assumptions, not fitted causal effects; historical player availability is not reconstructed.

## Rating tiers

Both directions use the 0–100 weighted composite described in [docs/RULES.md](docs/RULES.md):

| Tier | Both directions |
|---|---|
| TOP PRIORITY | 75+ |
| STRONG LEAN | 65–<75 |
| LEAN | 58–<65 |
| PASS | Below 58 or no market line |

TOP PRIORITY, STRONG LEAN and LEAN are logged as PLAY. The historical DraftKings research and paper ledger remain separate from the published composite.

## Daily publication and parlays

The workflow checks for the first tip every 15 minutes during the published Eastern-time polling hours. It targets 30–45 minutes before tip and accepts 20–45 minutes to allow for queue delay. An earlier same-day run can publish an early preview, and a pre-tip run replaces it. Completed or historical reruns do not overwrite today's published pregame report. The same run publishes `daily_market_log.csv` in the NBA-Model-Reports artifact.

The grading workflow runs at 8:15 AM Eastern, accounting for daylight saving time. Run `python3 grade_nba.py` from a full-history checkout to rebuild [the performance report](results/NBA_PERFORMANCE.md) and `data/nba_settled_log.csv` from published pre-tip reports and ESPN final scores. The latest pre-tip snapshot replaces earlier ratings, including PASS; both qualifying sides of a game share one ledger row and are counted separately. Missing or non-final ESPN games remain pending. A scoreboard fetch failure stops the run without publishing a partial report.

Generate up to **two** paper parlays using Over PLAY tiers from the report. Every ticket has exactly two legs, with distinct games. Rank by the product of the individual Four Factors probabilities under an independence assumption. The second ticket uses distinct games from the first when enough qualify. If fewer than two distinct games qualify, report no parlay. Check listed alternate availability before use.
