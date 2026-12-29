"""Publish a FanDuel-based slate view without changing the DraftKings ledger."""

from datetime import datetime, timedelta, timezone
import json
from itertools import combinations
from math import isfinite, prod
import re
from urllib.request import Request, urlopen

from model import ET, instant, number

TOP_RATINGS = {"TOP PRIORITY", "PLAY", "STRONG LEAN"}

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


def rating(primary, blend, guardrail, *, edge, under=False):
    if primary is None or blend is None or edge is None or guardrail != "PASS":
        return "PASS"
    if primary >= .55 and blend >= .52:
        if primary >= .63 and edge >= 5:
            return "TOP PRIORITY"
        if primary >= .57 and edge >= 3:
            return "STRONG LEAN"
    return "PASS"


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


def table_cell(value):
    value = re.sub(r"<\s*br\s*/?\s*>", " ", str(value), flags=re.IGNORECASE)
    return " ".join(value.replace("|", "/").split())


def write_slate(path, rows, day, *, generated=None, history=None):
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
    from slate_tracking import decisions

    slate = sorted(slate, key=lambda row: instant(row["tip_et"]))
    records = decisions(slate, day)
    if history is not None:
        saved = {(r["game_id"], r["market"]): r for r in history if r["date"] == day.isoformat()}
        for record in records:
            saved.setdefault((record["game_id"], record["market"]), record)
        records = sorted(saved.values(), key=lambda r: (instant(r["start_et"]), r["matchup"], r["market"]))
    lines = [f"# NBA daily picks · {day.isoformat()}", "",
             f"{stage} · Updated {now.astimezone(ET):%Y-%m-%d %I:%M %p} ET", "",
             "## PLAY vs. PASS Performance Scorecard", "",
             "| Decision | W–L | Win % |", "|---|---:|---:|"]
    for label, decision in (("PLAY decisions", "PLAY"), ("PASS decisions", "PASS")):
        settled = [r for r in history or [] if r["decision"] == decision]
        wins = sum(r.get("result") == "WIN" for r in settled)
        losses = sum(r.get("result") == "LOSS" for r in settled)
        pct = f"{wins / (wins + losses):.1%}" if wins + losses else "—"
        lines.append(f"| {label} | {wins}–{losses} | {pct} |")
    lines.extend(["", "Scorecard includes both markets at recorded alternates; pushes and pending games are excluded. "
                  "Historical LEAN ratings count as PASS and historical Under ratings were paper-only; "
                  "missing historical PASS decisions are not inferred. "
                  "Win % is the Four Factors probability; Market Blend is a separate screen.", ""])
    for side in ("Over", "Under"):
        lines.extend([f"## Table {1 if side == 'Over' else 2}: {side} Totals", "",
                      "| Start ET | Matchup | Away | Home | Total | Pick / Odds | Edge | Four Factors % | Market Blend % | Win % | Decision | Reason |",
                      "|---|---|---:|---:|---:|---|---:|---:|---:|---:|---|---|"])
        for record in (r for r in records if r["market"] == side):
            target, price = record["buy_down_line"], record["odds"]
            target = float(target) if target not in ("", None) else None
            price = float(price) if price not in ("", None) else None
            pick = f"{side} {target:g}" if target is not None else "—"
            pick += f" / {int(price):+d}" if price is not None else " / —"
            edge = f'{float(record["edge"]):+.1f}' if record["edge"] not in ("", None) else "—"
            chance = record.get("win_probability")
            chance = float(chance) if chance not in ("", None) else None
            pct = f"{chance:.1%}" if chance is not None else "—"
            blend = record.get("market_blend_probability")
            blend_pct = f"{float(blend):.1%}" if blend not in ("", None) else "—"
            ff = record.get("four_factors_probability")
            ff_pct = f"{float(ff):.1%}" if ff not in ("", None) else pct
            tip = instant(record["start_et"]).strftime("%I:%M %p").lstrip("0")
            cells = (tip, record["matchup"], f'{float(record["away_proj"]):.1f}',
                     f'{float(record["home_proj"]):.1f}', f'{float(record["total_proj"]):.1f}',
                     pick, edge, ff_pct, blend_pct, pct, record["decision"], record["reason"])
            lines.append("| " + " | ".join(table_cell(cell) for cell in cells) + " |")
        lines.append("")
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
