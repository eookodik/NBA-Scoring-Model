"""Publish a FanDuel-based slate view without changing the DraftKings ledger."""

from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import re
from urllib.request import Request, urlopen

from model import instant, number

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


def write_slate(path, rows, day):
    slate = [r for r in rows if r["forecast_date_et"] == day.isoformat()]
    lines = [f"## NBA pre-tip slate · {day.isoformat()}", "", "### PLAY and STRONG LEAN", ""]
    picks = []
    for row in slate:
        matchup = f'{TEAM_NAMES.get(row["away"], row["away"])} @ {TEAM_NAMES.get(row["home"], row["home"])}'
        for side, label in (("over", "Over"), ("under", "Under (paper)")):
            level = row[f"fd_{side}_rating"]
            if level in {"PLAY", "STRONG LEAN"}:
                picks.append(f'- **{level}** · {matchup} {label} {row[f"fd_{side}_target"]:g}')
    lines.extend(picks or ["No PLAY or STRONG LEAN at the available FanDuel totals."])
    lines.extend([
        "", "### Full slate", "",
        "| Tip ET | Matchup | FD total | Model total | Over -3 model % | Over rating | Under +3 model % | Under rating | injury_source summary |",
        "|---|---|---:|---:|---|---|---|---|---|",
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
        return label + (" · blocked" if row["fd_total"] is not None and row[guard] == "BLOCKED" else "")

    for row in slate:
        matchup = f'{TEAM_NAMES.get(row["away"], row["away"])} @ {TEAM_NAMES.get(row["home"], row["home"])}'
        total = f'{row["fd_total"]:g}' if row["fd_total"] is not None else "—"
        tip = instant(row["tip_et"]).strftime("%I:%M %p").lstrip("0")
        details = injury_summary(row).replace("|", "/").replace("\n", " ")
        lines.append(f'| {tip} | {matchup} | {total} | {row["four_factors"]:.1f} | {alt(row, "over")} | '
                     f'{rated(row, "over")} | {alt(row, "under")} | {rated(row, "under")} | {details} |')
    if not slate:
        lines.append("| — | No games in this slate | — | — | — | — | — | — | — |")
    lines.extend(["", f"FanDuel main totals use The Odds API when available, with [Odds & Markets]({source_url(day)}) as a fallback. "
                  "Percentages are Four Factors / 75–25 blend. DraftKings supplies movement. "
                  "Unders are paper picks. A dash marks an unavailable or stale FanDuel quote."])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
