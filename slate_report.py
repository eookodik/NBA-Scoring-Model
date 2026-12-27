"""Publish a FanDuel-based slate view without changing the DraftKings ledger."""

from datetime import datetime, timedelta, timezone
import json
from itertools import combinations
from math import isfinite, prod
import re
from urllib.request import Request, urlopen

from model import ET, instant, number

TOP_RATINGS = {"PLAY", "STRONG LEAN"}

TEAM_NAMES = dict(
    ATL="Hawks", BOS="Celtics", BKN="Nets", CHA="Hornets", CHI="Bulls", CLE="Cavaliers",
    DAL="Mavericks", DEN="Nuggets", DET="Pistons", GS="Warriors", HOU="Rockets",
    IND="Pacers", LAC="Clippers", LAL="Lakers", MEM="Grizzlies", MIA="Heat",
    MIL="Bucks", MIN="Timberwolves", NO="Pelicans", NY="Knicks", OKC="Thunder",
    ORL="Magic", PHI="76ers", PHX="Suns", POR="Trail Blazers", SAC="Kings", SA="Spurs",
    TOR="Raptors", UTAH="Jazz", WSH="Wizards",
)


def source_url(day):
    return f"https://oddsandmarkets.com/odds/nba?date={day.isoformat()}&market=total"


def read_board(page, day):
    for match in re.finditer(r"self\.__next_f\.push\((\[.*?\])\)</script>", page):
        stream = json.loads(match[1])
        if len(stream) < 2 or not isinstance(stream[1], str) or '"board":{' not in stream[1]:
            continue
        board, _ = json.JSONDecoder().raw_decode(stream[1].split('"board":', 1)[1])
        if (board["sport"], board["market"], board["date"]) == ("nba", "total", day.isoformat()):
            return board["events"]
    raise ValueError("FanDuel totals board not found")


def fanduel_totals(games, day, *, now=None, events=None, opening_quotes=None):
    if events is None:
        try:
            request = Request(source_url(day), headers={"User-Agent": "Mozilla/5.0"})
            with urlopen(request, timeout=12) as response:
                events = read_board(response.read().decode("utf-8"), day)
        except (OSError, ValueError, KeyError, TypeError):
            return {}
    now = now or datetime.now(timezone.utc)
    index = {(event["awayName"], event["homeName"]): event for event in events}
    totals = {}
    for game in games:
        event = index.get((TEAM_NAMES.get(game["away"]), TEAM_NAMES.get(game["home"])))
        tip = instant(game["tip_utc"])
        if event is None or event["dateEt"] != day.isoformat() or tip <= now:
            continue
        if abs(instant(event["startsAt"]) - tip) > timedelta(minutes=15):
            continue
        selections = {}
        openers = {}
        for row in event["rows"]:
            side = row.get("selectionKey")
            if side not in {"ou-over", "ou-under"}:
                continue
            if row.get("openerVenue") == "fanduel":
                price = re.fullmatch(r"(\d+(?:\.\d+)?)\s+([+−-]\d+)", row.get("openerText") or "")
                if price:
                    openers[side] = float(price[1]), int(price[2].replace("−", "-"))
            for cell in row["cells"]:
                if cell["venue"] != "fanduel" or not cell["listed"] or cell.get("format") != "american":
                    continue
                observed = cell.get("observedAt")
                if not observed or not timedelta(0) <= now - instant(observed) <= timedelta(minutes=20):
                    continue
                point = number(cell, "venueLine")
                if point is not None and isfinite(point) and 0 < point < 400:
                    selections.setdefault(side, set()).add(point)
        if opening_quotes is not None and openers and len({line for line, _ in openers.values()}) == 1:
            opening_quotes[game["game_id"]] = dict(
                fd_tracked_open=next(iter(openers.values()))[0],
                fd_tracked_open_over_price=openers.get("ou-over", (None, None))[1],
                fd_tracked_open_under_price=openers.get("ou-under", (None, None))[1],
                fd_tracked_open_source="Odds & Markets · reported FanDuel opener",
            )
        over, under = selections.get("ou-over"), selections.get("ou-under")
        if over and over == under and len(over) == 1:
            totals[game["game_id"]] = over.pop()
    return totals


def rating(primary, blend, guardrail, *, under=False):
    if primary is None or blend is None or guardrail != "PASS":
        return "PASS"
    if primary >= .55 and blend >= .52:
        if (under and min(primary, blend) >= .60) or (not under and primary >= .63):
            return "PLAY"
        if primary >= .57:
            return "STRONG LEAN"
        return "LEAN"
    return "LEAN" if under and primary >= .50 and blend >= .52 else "PASS"


def injury_summary(row):
    source = row.get("injury_source")
    if not source:
        return "ESPN review unavailable"
    parts = source.split(" | ")
    if source.startswith("ESPN ") and len(parts) > 1:
        changed = [p for p in parts[1:] if p.endswith(" pts") and not p.endswith("−0 pts")]
        return " / ".join(changed) if changed else "ESPN reviewed, no point deduction"
    return source


def rest_summary(row):
    if not row.get("away_rest_tag"):
        return "—"
    heavy = {side: row.get(f"{side}_heavy_starters", 0) >= 2 and row[f"{side}_rest_tag"].endswith("B2B")
             for side in ("away", "home")}
    return " / ".join(f"{side} {row[f'{side}_rest_tag']}" + (" (heavy starter minutes)" if heavy[side] else "")
                      for side in ("away", "home"))


def replacement_summary(row):
    parts = []
    for side in ("away", "home"):
        offset = row.get(f"{side}_replacement_offset")
        gross = row.get(f"{side}_injury_gross")
        if offset is None or gross is None:
            parts.append(f"{side} unavailable")
            continue
        detail = row.get(f"{side}_replacement_detail")
        status = row.get(f"{side}_replacement_status", "Unavailable")
        parts.append(f"{side} {gross:+.3f} + {offset:+.3f} = {gross + offset:+.3f} pts "
                     f"({status}{'; ' + detail if detail else ''})")
    return " / ".join(parts)


def b2b_summary(row):
    return " / ".join(f"{side} offense {row[f'{side}_b2b_offense']:+.3f}, "
                      f"opponent offense {row[f'{side}_b2b_defense']:+.3f} pts"
                      for side in ("away", "home"))


def matchup_name(row):
    return f'{TEAM_NAMES.get(row["away"], row["away"])} @ {TEAM_NAMES.get(row["home"], row["home"])}'


def top_picks(slate):
    picks = []
    for row in slate:
        level = row["fd_over_rating"]
        chance = row["fd_over_probability"]
        target = row["fd_over_target"]
        if level in TOP_RATINGS and chance is not None and target is not None:
            picks.append((row["game_id"], matchup_name(row), "over", level, target, chance))
    return picks


def suggested_parlays(picks):
    tickets = [
        (prod(leg[5] for leg in legs), legs)
        for legs in combinations(picks, 2)
        if all(leg[2] == "over" and leg[3] in TOP_RATINGS for leg in legs)
        and len({leg[0] for leg in legs}) == 2
    ]
    tickets.sort(key=lambda item: -item[0])
    selected = []
    used = set()
    for score, legs in tickets:
        games = {leg[0] for leg in legs}
        if games.isdisjoint(used):
            selected.append((score, legs))
            used.update(games)
            if len(selected) == 2:
                break
    return selected


def actual_alt_prices(row):
    offers = []
    for side in ("over", "under"):
        target = row[f"fd_{side}_target"]
        if target is None:
            continue
        for book, code in (("FanDuel", "fd"), ("DraftKings", "dk")):
            line = row.get(f"{code}_api_alt_{side}_line")
            price = row.get(f"{code}_api_alt_{side}_price")
            if code == "dk" and side == "over" and line is None:
                line, price = row.get("dk_actual_alt_line"), row.get("dk_actual_alt_price")
            if line == target and price is not None:
                offers.append(f"{book} {side.title()} {target:g} {int(price):+d}")
    return " / ".join(offers) or "—"


def write_slate(path, rows, day, *, generated=None):
    now = generated or datetime.now(ET)
    slate = [r for r in rows if r["forecast_date_et"] == day.isoformat()]
    first = min((instant(r["tip_et"]) for r in slate), default=None)
    if first is None:
        stage = "No scheduled games"
    elif now >= first:
        stage = "Post-tip snapshot"
    elif first - now <= timedelta(minutes=45):
        stage = "Pre-tip refresh"
    else:
        stage = "Early preview"
    lines = [
        f"# NBA daily picks · {day.isoformat()}", "",
        f"{stage} · Updated {now.astimezone(ET):%Y-%m-%d %I:%M %p} ET", "",
        "## PLAY and STRONG LEAN", "",
    ]
    picks = top_picks(slate)
    for _, matchup, side, level, target, chance in picks:
        lines.append(f"- **{level}** · {matchup} Over {target:g} · {chance:.1%}")
    if not picks:
        lines.append("No PLAY or STRONG LEAN at the available FanDuel totals.")
    lines.extend([
        "", "## Full slate", "",
        "| Tip ET | Matchup | Market Total | Model Total | Over -3 % | Over Rating | Under +3 % | Under Rating | Actual Alt Price | Injury Adjustments | Rest | Replacement Scoring | B2B Split | Late-Game Pace |",
        "|---|---|---:|---:|---|---|---|---|---|---|---|---|---|---|",
    ])

    def alt(row, side):
        target = row[f"fd_{side}_target"]
        primary, blend = row[f"fd_{side}_probability"], row[f"fd_{side}_blend"]
        if target is None or primary is None or blend is None:
            return "—"
        return f"{target:g} · {primary:.1%} / {blend:.1%}"

    def rated(row, side):
        label = row[f"fd_{side}_rating"]
        guard = "guardrail_status" if side == "over" else "under_guardrail_status"
        return label + (" (paper)" if side == "under" else "") + (" · blocked" if row["fd_total"] is not None and row[guard] == "BLOCKED" else "")

    for row in slate:
        total = f'{row["fd_total"]:g}' if row["fd_total"] is not None else "—"
        tip = instant(row["tip_et"]).strftime("%I:%M %p").lstrip("0")
        details = injury_summary(row).replace("|", "/").replace("\n", " ")
        lines.append(f'| {tip} | {matchup_name(row)} | {total} | {row["four_factors"]:.1f} | {alt(row, "over")} | '
                     f'{rated(row, "over")} | {alt(row, "under")} | {rated(row, "under")} | {actual_alt_prices(row)} | {details} | {rest_summary(row)} | '
                     f'{replacement_summary(row)} | {b2b_summary(row)} | {row["late_game_script"]} {row["late_game_adjustment"]:+.3f} pts |')
    if not slate:
        lines.append("| — | No games in this slate | — | — | — | — | — | — | — | — | — | — | — | — |")
    lines.extend(["", f"Market totals are FanDuel via The Odds API or the [public fallback]({source_url(day)}). "
                  "Percentages are Four Factors / 75–25 blend. DraftKings supplies movement. "
                  "Unders are paper-only, including PLAY and STRONG LEAN ratings; they are excluded from active picks and parlays. "
                  "Under guardrails also block raw model totals more than 6 points below the current DraftKings line. "
                  "Replacement shows gross injury deduction + offset = net; unavailable inputs do not produce an offset. "
                  "B2B defense is the points added to the opponent, and late-game pace is a total-points change. "
                  "Adjustments are shown to 0.001 point; a dash marks an unavailable value or exact alternate price.", "",
                  "## Suggested daily parlays", ""])
    tickets = suggested_parlays(picks)
    if not tickets:
        lines.append("No parlay. At least two distinct games need a PLAY or STRONG LEAN.")
    for index, (score, legs) in enumerate(tickets, 1):
        labels = [f"{leg[1]} {leg[2].title()} {leg[4]:g} ({leg[3]})" for leg in legs]
        lines.append(f"- **Parlay {index} · {score:.1%} estimated** · " + " + ".join(labels))
    if tickets:
        lines.extend(["", "Paper estimates multiply the individual Four Factors probabilities under an independence assumption. "
                      "Check that the listed alternates are available before use."])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
