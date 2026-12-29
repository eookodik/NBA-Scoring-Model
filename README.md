# NBA Over Model V1.0

The current published slate methodology is in [docs/RULES.md](docs/RULES.md).
The V1 audit and guardrail descriptions below document the historical research
pipeline and do not describe the current slate grading rules.

[Today’s NBA picks and parlays](results/README.md) · [Permanent NBA model instructions](NBA_INSTRUCTIONS.md)

Independent NBA team scores and game totals, with a rolling 2026–27 audit and FanDuel Over-only slate output. Python 3.10 or newer with the standard library. Run the commands from the extracted folder. The included data covers October 20 through December 7, 2026 ET.

## Files

| File | Purpose |
|---|---|
| collect.py | Pull date-by-date ESPN schedules, final scores, team boxes and archived sportsbook totals |
| model.py | Rebuild pregame team forecasts, grade results and render the optional daily slate |
| games.csv | Observed game inputs, quarter splits, estimated possessions and archived market source by game |
| reports/walk_forward.csv | One row per game with pregame forecast, market, final, grades and eligibility |
| reports/metrics.json | Error, bias, paired market results and mismatch splits |
| fanduel_slate.csv | Input template for one daily slate in screenshot order |

The two CSV audit files open directly in Excel.

## Reproduce or update

```bash
python3 model.py
python3 collect.py --season 2027 --start 2026-10-20 --end 2026-12-08 --refresh-from 2026-12-08
python3 model.py --slate fanduel_slate.csv
```

Use the included games without a network connection for the first command. For a daily refresh, set the end date to the slate date and refresh any days previously collected before their finals. Include the season start each time so training history stays intact. The collector caches ESPN responses locally. A failed scoreboard fetch stops the run. A failed final box fetch is marked in the game data and excluded from the possession profiles. The archived market subset is reported separately.

## Pregame forecast

Freeze team and league inputs at the start of the game's Eastern calendar date. Prior results come only from earlier calendar dates. Use current-season team data and fixed generic opening priors of 112 points and 99 possessions. The league baselines shrink toward these priors until there is adequate season data.

- Estimate shared game possessions by averaging each team's FGA + 0.44 × FTA − offensive rebounds + total turnovers. Normalize pace to 48 minutes during overtime. Compute offensive and defensive points per 100 estimated possessions.
- For each team, shrink its last 20 available box scores toward the prior league baseline with six games of prior weight. Blend in up to 20% weight on its last six box scores. The forecast pace averages the teams' blended pace.
- For each offense, add 75% of the sum of its offensive rating deviation and the opponent's defensive rating deviation to league efficiency. Multiply by pace ÷ 100. Add the prior league's expected overtime scoring, split evenly across sides. Apply a provisional ±1.1-point home/away score split and −0.6 scoring points for a team on the second night of a back-to-back. Remove the venue adjustment at neutral sites.
- Cross-check separately using each offense's last 18 points scored and the opponent's points allowed, shrunk toward league scoring with six prior games. Use that as the opening fallback if either team has fewer than five prior boxes. Both models use the same rest, venue and lineup scenario inputs. They provide two estimates from related data.
- Lineup adjustments are sourced, timestamped user inputs in team scoring points. Use the NBA injury report for availability and record the net scoring effect on the appropriate side. Leave historical injury impacts blank unless a pregame source and an adjustment are available. The bundled backtest uses zero lineup adjustments. The coefficients and category thresholds are provisional.
- The ledger forecasts each team's score and records the implied margin, independent total, model total minus 3, and scoring cross-check. Market fields are added after the forecasts. Final totals include overtime. Second-half diagnostics cover regulation quarters three and four.

Sources: [NBA stats glossary](https://www.nba.com/stats/help/glossary), [NBA injury reports](https://www.nba.com/players/injury-report), and the ESPN summary URL on each games.csv row. The possession estimate is the implementation's box-score approximation. ESPN's archived book, open and close come from its summary's published odds fields.

## FanDuel slate

Match ESPN game IDs and give every screenshot row a unique slate_order. A row with missing odds stays in the full slate as PASS. Enter the main total and the exact available alternate, with pre-tip capture time including a UTC offset and the FanDuel source. Include the alternate price when known. The suggested lower and upper half-points surround FanDuel minus three. Use the lower available half-point if the exact target is unavailable and the choice is between the adjacent half-points. Enter the alternate you verified. The software keeps the actual line distinct from the hypothetical target and grades them independently. For historical open and close, include only independently verified FanDuel values and record their provenance in the source field.

Set injury_review to Clear, Adjusted or Pending. Clear and Adjusted require a timestamp before tip and a source. Enter signed points adjustments if applicable. The engine rejects post-tip evidence. For archived NBA games with only ESPN DraftKings odds, the FanDuel fields remain blank.

PLAY requires both projections at least five points above the verified alternate. STRONG LEAN requires both at least three above. LEAN indicates a smaller edge or model disagreement. PASS covers insufficient edge or missing required evidence. The provisional 10-point projected margin flag caps a PLAY at STRONG LEAN and keeps that game out of parlay suggestions. It applies no automatic total deduction. The report lists the full slate, then individual PLAYs and STRONG LEANs with rank and stars, then distinct Over-only parlays if at least four legs qualify. All displays retain screenshot sequence. Stars are tiers rather than calibrated probabilities.

## Reading the audit

The bundle includes 340 ESPN regular-season finals and 340 complete boxes. The pace-and-efficiency model is available for 262 games after the warm-up. Compare each model and the closing market on the same rows. The reported alternate hit rate for archived DraftKings close minus three is a threshold simulation. FanDuel coverage, alternate prices, sportsbook availability, and return on investment are unverified for this historical sample.

The 10-point projected-margin group is a pregame diagnostic. The 15-point actual third-quarter margin group is a postgame diagnostic. The latter cannot be used as a pregame input. Both group comparisons are descriptive. December 1 onward is a recent chronological evaluation window rather than a prospective holdout.

## Four Factors PPP backtest

Run `python3 ppp.py` from the repo root to reproduce the 262-game benchmark through December 7 and the separate December 8 forecasts. Inputs are `ppp_games.csv` and `ppp_boxes.csv`. The latter contains final ESPN box totals and end-of-game timestamps. To regenerate it after running the collector for a new end date, use `python3 ppp.py --games path/to/games.csv --boxes path/to/boxes.csv --extract-from cache/boxes`. Outputs are in `reports/ppp/`. The existing V1 forecast remains in the workflow alongside the Four Factors market log.

Missing cached boxes are reported and omitted from Four Factors history; both sides of an incomplete game are omitted together. The game itself remains in the evaluation.

The four inputs are eFG% = (FGM + 0.5 × 3PM) / FGA, TOV% = turnovers / estimated possessions, ORB% = ORB / (ORB + opposing DRB), and FTr = FTA / FGA. Each team’s offense and opposing defensive allowance use 60% season-to-date and 40% seven-game EWMA with a three-game half-life. Season and recent profiles shrink toward the prior league baseline with six and two games of prior weight, respectively. Matchup rates apply 75% of the sum of the offensive and opposing defensive deviations from league average. The scoring formula estimates PPP from the four rates and prior league free-throw accuracy, anchoring the matchup differential to observed league PPP. It approximates FG% as eFG% minus 0.06 for the rebound term.

The Four Factors forecast retains V1 pace, home advantage and expected overtime. It incorporates separate B2B offensive fatigue and opponent eFG/FTr increases, a projected-margin-based fourth-quarter scoring scenario, and an automatic replacement-scoring offset to eligible live injury deductions. The exact provisional formulas and missing-data rules are in [NBA_INSTRUCTIONS.md](NBA_INSTRUCTIONS.md); the daily market log contains the adjustment breakdown. Manual injury scenarios remain net inputs. Historical injury and replacement inputs were unavailable, so the replay does not validate the live replacement effect. Previously committed benchmark artifacts reflect the older equation until regenerated. The weighted forecast uses 60% Four Factors and 40% simple scoring.

Games are forecast in Eastern-date batches using earlier-date games only. The replay verifies each previously used end-of-game timestamp precedes the earliest tip of the forecast date. The historical ESPN feed supplies the final event timestamp as an availability proxy. Market totals enter only after each score forecast. Smoothed Over probabilities use each model’s own earlier benchmark residuals, with a minimum of 30. The 55% screen is an illustrative probability rule. It does not assume an available alternate, a posted price, or a return on investment. DraftKings close-minus-three is the historical test threshold. The December 8 outcomes enter neither the 262-game benchmark nor its calibration history.

### Opening-line follow-up

The same `python3 ppp.py` run includes the opening-line experiment under `market_followup` in the metrics JSON. ESPN's archived DraftKings open comes from the game-level `ppp_games.csv` snapshot. The paired benchmark requires both an archived open and close. The fixed market blend is 75% DraftKings open and 25% raw Four Factors, with no simple scoring term. The CSV audit keeps the raw gap and flags absolute gaps strictly above six points. The filter is a market-disagreement diagnostic and does not identify the reason for disagreement. A team-score estimate from the market blend splits its change to the Four Factors total evenly across both teams, preserving the original projected margin.

Each model's residual mean and sample standard deviation use earlier benchmark dates only. The spread test multiplies that standard deviation by 1.25 without changing the total forecast. The full and filtered probability results use the same historical DraftKings close-minus-three targets. Closing lines are applied at grading and evaluation. They are not opening-time inputs, and historical alternate prices are unavailable. The excluded group is also reported to show how the screen affects coverage and accuracy.

### Ridge residual and late line-movement replay

The `anti_steam` metrics compare raw Four Factors, the fixed opening anchor, and a ridge residual model. Ridge predicts final total minus DraftKings open using eight pregame, recency-weighted matchup factor deviations from league rates and two back-to-back flags. Ridge standardizes on prior completed benchmark dates, uses a fixed penalty of 25 and an unpenalized intercept, and falls back to the fixed anchor before 40 prior eligible games. It retrains once per Eastern date. The 219-game fitted-only sample is also summarized. Both residual spread settings are reported, including the fixed 1.25 multiplier.

The guardrail blocks Over selections when DraftKings closes at least one point below its reported open. Apply it at the closing quote. Forecast totals use the opening quote and earlier-game features. For this retrospective replay, the closing quote supplies the guardrail and the hypothetical closing-total-minus-three target. The blocked group gets no selections; its Brier score describes the forecasts in that group. Recomputing Brier on the allowed group changes coverage, not the forecasts. The odds archive does not establish individual quote timestamps, alternate availability or alternate prices.

To evaluate the user-supplied Spurs–Grizzlies market as a held-out scenario without editing the archived inputs, run:

```bash
python3 ppp.py --holdout-market 401937080 219.5 217.5 --out reports/ppp-scenario
```

### Combined filter and daily market log

The combined filter applies the 55% Four Factors wide-spread threshold and the late anti-steam guardrail, then requires the original-spread 75/25 blend to be at least 52% on the same buy-down target. The metrics also show a sensitivity with the wider blend distribution. Brier scores are reported both on games eligible before the Four Factors threshold and on selected games.

GitHub Actions writes `reports/ppp/daily_market_log.csv` inside the NBA-Model-Reports artifact. ESPN supplies the quoted DraftKings open, latest pregame total, and standard Over price when available. Scheduled games are labeled PREGAME_SNAPSHOT. The archived closing line appears after the final is collected. The movement guardrail reflects the latest available line and can change before tip. The log includes both models' Over probabilities at the quoted main line and its three-point buy-down. Live residual calibration updates only after earlier-date finals. The December 7 benchmark stays fixed.

Record one observed, pre-tip DraftKings alternate Over per game in `dk_alt_quotes.csv`, using its game ID, exact alternate total, American price, timestamp with offset, and a source. Enter `placed_stake` only for a wager actually placed at that quote. The tested feed provides standard prices. The automated paper fallback and verified-quote tracking are described below. Until entered, the alternate price and its break-even stay blank. American break-even is 52.38% at -110, 61.54% at -160, and 64.91% at -185. For a whole-number alternate, the comparison conditions the model probability on a non-push. The full market ledger and metrics grade the recorded alternate separately. Realized ROI uses settled profit divided by actual settled stakes, with zero profit on pushes.

### Main line versus buy-down ROI comparison

The daily CSV sets `roi_qualifies` when wide Four Factors is at least 55% on the three-point target, the guardrail passes, and the original-spread market blend is at least 52% on that target. Both EV calculations use the wide Four Factors probability at the corresponding line and include pushes where a line is a whole number. CSV probabilities, break-even and EV use decimals. The Actions summary displays percentages.

The live comparison tracks one paper unit per side at the first qualifying pre-tip main snapshot. The opening and current quote determine the rule for that snapshot. The main side uses its recorded price or −110 if unavailable. The three-point side uses the first verified pre-tip price supplied for that exact frozen line. A quote for a different line and the −170 assumption both stay out of verified alternate settlement. Current daily rows use the latest available snapshot for that report, and the cumulative ledger keeps the frozen lines. The separate stake-based audit still grades actual wagers entered in `dk_alt_quotes.csv`.

The workflow carries the ledger forward in a rolling 90-day GitHub Actions artifact. It merges the prior tracker before recording new games and settles both sides using final scores. The cumulative table shows total qualifying, priced and settled picks, plus mean per-quote break-even. The historical table prices the same qualifying 262-game replay sample at fixed −110 and −170, using the archived closing threshold and its three-point reduction. Actual alternate-market availability was not measured for the backtest.

### Injury flag and Under paper track

`injury_adjusted` is Yes when a timestamped manual pregame point adjustment changes either team's score, and No otherwise. The daily workflow reads the existing `fanduel_slate.csv` input for those adjustments. An injury review with zero point changes is No. Each paper ledger freezes the flag at the first qualifying snapshot. Older Over picks with no stored flag are Unknown in the comparison.

The separate Under watch uses wide Four Factors Under probability of at least 55% and original-spread 75/25 Blend Under probability of at least 52%, both at the DraftKings main total plus three. The current or closing total minus open must be less than +1.0. A missing open or current total leaves the guardrail unavailable. Qualifying Unders are recorded in `under_live_ledger.csv` and graded at the frozen main and main-plus-three lines. The Actions summary compares paper hit rates for both sides by injury flag. It counts wins, losses and pushes without assuming an Under alternate price. The existing Over selection rules and price-based Over ROI report remain in place.

### Scheduled pre-tip inputs

The workflow fetches ESPN's structured NBA injuries endpoint before reviewing today's remaining games, joining athletes by ESPN ID to earlier final box scores. Questionable rotation players (at least 24 MPG) are flagged. For Out and Doubtful rotation players it estimates replacement PTS/36, usage redistribution and defensive impact using a box-score-derived player DRtg proxy. Missing player rates, replacement minutes and feed failures are reported as incomplete; they do not qualify an Over. These are provisional estimates, not observed on-court ratings, and ESPN is not independent verification of the official NBA report.

ESPN cumulative player points and minutes are converted to per-36 rates, with PTS/36 clamped to 5–42 and player DRtg to 98–126. Unlogged rates default to 14 PTS/36 and 113.5 DRtg.

The DraftKings market in the checked ESPN feed exposes the standard total and its prices. Only a separately identified DraftKings alternate at the exact target can populate the actual-price field. When it is unavailable, the pregame log records the exact paper target and an assumed −170 in the paper columns. The separate paper-price table settles that assumption on one paper unit, while verified-quote ROI and actual-stake ROI remain separate. The ledger freezes the paper price with the original qualifying snapshot.

The 10:23 a.m. ET run settles earlier games and publishes the morning report. A second schedule checks the first NBA tip every 15 minutes between 9 a.m. and 11 p.m. ET. It targets a 30–45 minute lead and accepts a 20–45 minute actual window to absorb normal GitHub queue delays. Only an in-window check runs the full pre-tip refresh. New automated paper picks are frozen no earlier than 45 minutes before the first tip. The report records a pregame snapshot, and the archived close is available when ESPN publishes it. GitHub scheduling is best effort.

The published report uses separate Over and Under tables. `results/daily_slate.json` and `results/history_log.csv` retain the latest pre-tip decision for each market; after tip it is frozen. Games first seen after tip are recorded as ungradable PASS rows, not retroactive picks. Prior-day entries with an available alternate line are graded against ESPN final scores, including overtime. The scorecard compares Over and Under PLAY and PASS results, excluding pushes and pending games, and backfills recorded graded ratings from `data/nba_settled_log.csv`. Historical Under ratings were paper-only, and missing historical PASS results are not inferred. Win % is the Four Factors probability; Market Blend is a separate screening probability. Both directions use the same probability and two-forecast edge tier thresholds, with their respective guardrails. DraftKings supplies the line movement; the FanDuel alternate supplies the reported edge. A drop of at least 1.5 points blocks an Over only if its edge is below 3.5 points; an edge of at least 4 points is marked `[BUY_LOW_OVER]`. The two-sided 106-point floor has a ranked top-eight offense exception at 122/102 and pace 102. Once all 30 teams have five boxes, a top-eight offense against a bottom-eight defense gets 2.5 points if its primary creator is active; otherwise a pair of top-ten pace teams gets 2.0. A fresh spread of at least 14.5 blocks an Over only when the underdog's primary creator is Out.

### The Odds API

Set the repo secret `ODDS_API_KEY` for live `basketball_nba` standard totals, spreads and American odds from DraftKings and FanDuel. Requesting both markets consumes more API credits than totals alone. The workflow uses a free quota check, reserves 10 credits, and falls back to ESPN DraftKings and the existing public FanDuel board if the API cannot supply a fresh quote. DraftKings' opener and opener prices come from ESPN when available. The public board's reported FanDuel opener is logged when explicitly attributed to FanDuel. The live API supplies current quotes. Its first daily observation for each book is carried forward with its timestamp and price as a separate field. It is not presented as a sportsbook opener or used as a substitute for the DraftKings guardrail opener.

Every Odds API request specifies `regions=us` and `bookmakers=fanduel,draftkings`.

The pre-tip refresh requests the event-level `alternate_totals` market only for games that clear an Over or Under screen. Both books share one request per screened event in that refresh. The exact three-point alternate and its American price must be published by that book. The daily log records both directions when available. Only an exact DraftKings Over quote replaces the verified Over paper-ledger price. Missing alternates remain blank in actual-price fields and can still use the separately labeled −170 paper assumption. A manual quote remains an explicit override.
