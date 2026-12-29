# NBA slate methodology

The published slate uses completed games available before each Eastern calendar day.
Team profiles combine opponent-adjusted season statistics (45%), a last-ten EWMA
(35%, three-game half-life), and last-five averages (20%). The profiles cover
offensive and defensive rating, pace, eFG%, three-point attempt rate, free-throw
rate, turnover rate and offensive rebounds. Sparse histories are shrunk toward
league averages; older boxes without three-point attempts use the league rate.

ESPN injuries and team player statistics inform replacement scoring, usage
redistribution, defensive collapse and lineup pace. Player PTS/36 is clamped to
5–42 and DRtg to 98–126, with 14 and 113.5 as unlogged defaults. Replacement
minutes are assigned to available rotation players, then to a default replacement
if needed. A key defender's loss can add 1.5–4.5 points to the opponent.
These estimates are not measured on-court effects. An away back-to-back subtracts
1.8 offensive points and adds 1.5 to the opponent; a home back-to-back subtracts
0.8 and adds 0.8 to the opponent.

When a current FanDuel or DraftKings total is available, the final total is
75% model and 25% market, plus 0.35 times the same book's current-minus-opening
move. If no attributed opener exists, no movement adjustment is applied. A
first-observed quote is identified as such and is not a verified opener.
Team totals are clamped to 85–145 and game totals to 175–275. Missing market
prices are not invented.

Over targets are main minus three; Under targets are main plus three. Four Factors,
the 75/25 market blend before the steam adjustment, and the final probability use
a normal distribution with 12-point standard deviation at the respective target.
Edge is final win probability minus the
implied probability of the actual alternate price, in percentage points.
TOP PRIORITY requires at least 4.5 points of edge and 57% win probability;
STRONG LEAN requires at least 3 but less than 4.5 points of edge and 54.5%
win probability. Other cases, including missing exact alternate prices, are PASS.

The scorecard counts settled historical PLAY and PASS entries, excluding pushes,
pending games, and snapshots with impossible team or game projections. The
history freezes pre-tip snapshots; a game first encountered
after tip is recorded as an ungradable PASS rather than a retroactive pick.
Today's non-final games remain visible after tip. The upcoming section includes
future ET dates within 72 hours. Cancelled and postponed games are excluded.
All displayed games and both markets are exported to `daily_slate.json` and
tracked in `history_log.csv`. Historical Under ratings were paper-only; missing
historical PASS decisions are not inferred.
