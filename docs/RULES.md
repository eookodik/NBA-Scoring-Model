# NBA slate methodology

The published slate uses completed games available before each Eastern calendar
day. Team profiles combine 60% season statistics and 40% seven-game EWMA
(three-game half-life), with shrinkage toward league priors. Four Factors and
pace matchup calculations feed the raw model. When a current FanDuel or
DraftKings total is available, the final total is **75% current market and 25%
raw model**, with no separate movement adjustment. The market team split uses
the pre-injury model margin so an offensive absence does not reduce the
opponent's projection. Without a market, the raw forecast remains available,
but no market decision can be made.

ESPN injuries and player statistics inform replacement scoring and lineup
pace. An OUT player already known to have missed at least four of the last seven
games is not adjusted again. Defensive-collapse boosts require a recent
appearance and a verified defensive rating or box-score defensive proxy
identifying an anchor; unknown boxes do not count as missed games or evidence
of an anchor. The estimates are provisional, not measured lineup effects.
Negative injury-driven pace adjustments are not applied to both teams. An away
back-to-back subtracts 1.8 offensive points and adds 1.5 to the opponent; a
home back-to-back subtracts 0.8 and adds 0.8 to the opponent.

Over targets are main minus three; Under targets are main plus three. Win
probability uses a normal distribution with residual variance shrunk toward a
12-point standard-deviation prior. A 0–100 composite combines bounded subscores:

| Weight | Subscore |
|---|---|
| 35% | 50 + 5 × directional projection-to-target points |
| 25% | 50 + 180 × (win probability − 0.5) − 1.5 × (standard deviation − 12) − 4 × injury uncertainty |
| 25% | 50 + 4 × directional raw-model-to-market points + 2 × directional pace deviation from league |
| 15% | 65 + 5 × directional same-book current-minus-verified-open movement − 100 × (implied probability − 110/210) |

Each subscore is clamped to 0–100. Direction is +1 for Overs and −1 for Unders.
Injury uncertainty sums rotation players' minutes/36 (capped at 1 per player),
weighted 1 for Doubtful and 0.5 for Questionable. Missing injury review uses
the neutral prior. Manual defensive-collapse inputs require a sourced pre-tip
review and the corresponding `*_defense_collapse_verified` flag.
Missing movement is neutral; missing price uses the −110 prior solely for
scoring and is displayed as unavailable. A missing exact alternate price does
not block a rating, but such a rating is indicative, not a verified offer.
No single signal is a veto. Composite tiers are PLAY (TOP PRIORITY) at 75+,
PLAY (STRONG LEAN) at 65+, PLAY (LEAN) at 58+, and PASS below 58.
Displayed probability edge uses the actual alternate price when available.

The scorecard counts settled historical PLAY and PASS entries, excluding pushes,
pending games, and snapshots with impossible team or game projections. The
history freezes pre-tip snapshots; a game first encountered after tip is
recorded as an ungradable PASS rather than a retroactive pick. Historical
ratings are preserved rather than reclassified. All displayed games and both
markets are exported to `daily_slate.json` and tracked in `history_log.csv`.
