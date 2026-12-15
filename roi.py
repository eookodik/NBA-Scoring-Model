"""Equal-stake Over comparison and first-qualifying-quote tracking."""

import csv
from datetime import datetime, timezone
from pathlib import Path
from statistics import mean

from model import grade, instant, number, read_csv

MAIN_DEFAULT = -110
ALT_DEFAULT = -170
LEDGER_FIELDS = (
    "game_id", "tip_et", "away", "home", "main_capture_utc", "main_line", "main_price", "main_price_source",
    "main_p_win", "main_p_push", "alt_line", "alt_price", "alt_capture_utc", "alt_quote_source",
    "alt_p_win", "alt_p_push", "actual_total", "injury_adjusted", "alt_paper_price", "alt_paper_price_source",
)


def win_profit(price):
    return 100 / -price if price < 0 else price / 100


def ev(p_win, p_push, price):
    if p_win is None or price is None:
        return None
    return p_win * win_profit(price) - (1 - p_win - p_push)


def select(ff_buy_down, blend_buy_down, guardrail, ff_threshold, blend_threshold):
    return (
        guardrail == "PASS" and ff_buy_down is not None and ff_buy_down >= ff_threshold
        and blend_buy_down is not None and blend_buy_down >= blend_threshold
    )


def matching_alt_quote(row, target):
    return (target is not None and row["dk_actual_alt_line"] == target
            and row["dk_actual_alt_price"] is not None)


def comparison_fields(row, qualifies):
    matched = matching_alt_quote(row, row["dk_log_buy_down"])
    main_quote = row["dk_main_over_price"]
    main_price = main_quote if main_quote is not None else MAIN_DEFAULT
    alt_price = row["dk_actual_alt_price"] if matched else ALT_DEFAULT
    return dict(
        roi_qualifies=qualifies,
        roi_main_price=main_price if qualifies else None,
        roi_main_price_source=("RECORDED" if main_quote is not None else "ASSUMED") if qualifies else None,
        roi_main_break_even=1 / (1 + win_profit(main_price)) if qualifies else None,
        roi_main_ev=ev(row["roi_main_p_win"], row["roi_main_p_push"], main_price) if qualifies else None,
        roi_alt_price=alt_price if qualifies else None,
        roi_alt_price_source=("RECORDED" if matched else "DISPLAY_ESTIMATE") if qualifies else None,
        roi_alt_break_even=1 / (1 + win_profit(alt_price)) if qualifies else None,
        roi_alt_ev=ev(row["roi_alt_p_win"], row["roi_alt_p_push"], alt_price) if qualifies else None,
    )


def results(rows, side):
    priced = [r for r in rows if number(r, f"{side}_price") is not None]
    graded = [(r, grade(number(r, "actual_total"), number(r, f"{side}_line"))) for r in priced]
    settled = [(r, outcome) for r, outcome in graded if outcome is not None]
    evs = [ev(number(r, f"{side}_p_win"), number(r, f"{side}_p_push"), number(r, f"{side}_price")) for r in priced]
    wins, losses, pushes = (sum(result == code for _, result in settled) for code in "WLP")
    units = sum(win_profit(number(r, f"{side}_price")) if result == "W" else -1 if result == "L" else 0
                for r, result in settled)
    return dict(qualifying_picks=len(rows), priced_picks=len(priced), settled_picks=len(settled),
                wins=wins, losses=losses, pushes=pushes, hit_rate=wins / (wins + losses) if wins + losses else None,
                break_even=mean(1 / (1 + win_profit(number(r, f"{side}_price"))) for r in priced) if priced else None,
                units=units if settled else None, roi=units / len(settled) if settled else None,
                mean_ev=mean(x for x in evs if x is not None) if any(x is not None for x in evs) else None)


def compare(rows):
    return {side: results(rows, side) for side in ("main", "alt")}


def historical_comparison(rows):
    sample = [
        dict(actual_total=r["actual_total"], main_line=r["close"], alt_line=r["buy_down_target"],
             main_price=MAIN_DEFAULT, alt_price=ALT_DEFAULT, main_p_win=r["roi_main_p_win"],
             main_p_push=r["roi_main_p_push"], alt_p_win=r["roi_alt_p_win"], alt_p_push=r["roi_alt_p_push"])
        for r in rows if r["roi_qualifies"]
    ]
    return compare(sample)


def update_ledger(prior, forecasts, log_date, *, as_of=None, under=False, allow_new=True):
    as_of = as_of or datetime.now(timezone.utc)
    frozen = {r["game_id"]: dict(r, injury_adjusted=r.get("injury_adjusted") or "Unknown") for r in prior}
    if len(frozen) != len(prior):
        raise ValueError("Duplicate game in ROI ledger")
    qualifier = "under_paper_qualifies" if under else "roi_qualifies"
    for row in forecasts:
        key = row["game_id"]
        recorded = frozen.get(key)
        snap = row["dk_main_captured_utc"]
        if (allow_new and recorded is None and row["forecast_date_et"] == log_date.isoformat() and row[qualifier]
                and row["dk_line_type"] == "PREGAME_SNAPSHOT" and snap
                and instant(snap) <= as_of < instant(row["tip_et"]) and row["actual_total"] is None):
            recorded = dict(game_id=key, tip_et=row["tip_et"], away=row["away"], home=row["home"], main_capture_utc=snap,
                            main_line=row["dk_current_or_close"], main_price=None if under else row["roi_main_price"],
                            main_price_source=None if under else row["roi_main_price_source"],
                            main_p_win=row["ff_under_standard"] if under else row["roi_main_p_win"],
                            main_p_push=row["roi_main_p_push"], alt_line=row["dk_under_buy_up"] if under else row["dk_log_buy_down"],
                            alt_price=None, alt_capture_utc=None, alt_quote_source=None,
                            alt_p_win=row["ff_under_buy_up"] if under else row["roi_alt_p_win"],
                            alt_p_push=row["under_buy_up_p_push"] if under else row["roi_alt_p_push"],
                            actual_total=None, injury_adjusted=row["injury_adjusted"],
                            alt_paper_price=None if under else row.get("dk_paper_alt_price"),
                            alt_paper_price_source=None if under else row.get("dk_paper_alt_price_source"))
            frozen[key] = recorded
        if recorded is None:
            continue
        if row["actual_total"] is not None:
            recorded["actual_total"] = row["actual_total"]
        if (not under and number(recorded, "alt_price") is None and matching_alt_quote(row, number(recorded, "alt_line"))
                and instant(row["dk_alt_capture_utc"]) <= as_of):
            recorded.update(alt_price=row["dk_actual_alt_price"], alt_capture_utc=row["dk_alt_capture_utc"],
                            alt_quote_source=row["dk_alt_source"])
    return sorted(frozen.values(), key=lambda r: (instant(r["tip_et"]), r["game_id"]))


def save_live(path, prior_path, rows, log_date, *, under=False, allow_new=True):
    prior = read_csv(prior_path) if prior_path is not None and prior_path.exists() else []
    ledger = update_ledger(prior, rows, log_date, under=under, allow_new=allow_new)
    with Path(path).open("w", newline="", encoding="utf-8") as handle:
        writer = csv.DictWriter(handle, fieldnames=LEDGER_FIELDS)
        writer.writeheader()
        writer.writerows(ledger)
    return ledger


def paper_hit_rates(ledger, *, under=False):
    """Grade both frozen thresholds even if no price is available."""
    groups = {"All": ledger}
    for flag in ("Yes", "No", "Unknown"):
        groups[flag] = [r for r in ledger if r["injury_adjusted"] == flag]
    result = {}
    for flag, group in groups.items():
        result[flag] = {}
        for side in ("main", "alt"):
            grades = [grade(number(r, "actual_total"), number(r, f"{side}_line")) for r in group]
            if under:
                grades = [{"W": "L", "L": "W"}.get(outcome, outcome) for outcome in grades]
            wins, losses, pushes = (grades.count(code) for code in "WLP")
            result[flag][side] = dict(picks=len(group), wins=wins, losses=losses, pushes=pushes,
                                      hit_rate=wins / (wins + losses) if wins + losses else None)
    return result


def paper_markdown(over, under):
    lines = [
        "### Separate Under paper track and Over comparison", "",
        "| Injury adjustment | Over picks | Over main W–L–P | Over −3 W–L–P | Under picks | Under main W–L–P | Under +3 W–L–P |",
        "|---|---:|---:|---:|---:|---:|---:|",
    ]

    def grade_cell(summary):
        rate = summary["hit_rate"]
        record = f"{summary['wins']}–{summary['losses']}–{summary['pushes']}"
        return f"{record} ({rate:.1%})" if rate is not None else record

    for flag in ("All", "Yes", "No", "Unknown"):
        o, u = over[flag], under[flag]
        lines.append(f"| {flag} | {o['main']['picks']} | {grade_cell(o['main'])} | {grade_cell(o['alt'])} | "
                     f"{u['main']['picks']} | {grade_cell(u['main'])} | {grade_cell(u['alt'])} |")
    lines.extend(["", "These are paper hit rates at the frozen thresholds, regardless of quote availability. "
                  "Under qualification uses main +3, blocks moves at or above +1.0, and blocks raw model totals more than 6 points below DraftKings. "
                  "Unknown marks older picks without an injury flag.", ""])
    return "\n".join(lines)


def markdown_table(title, comparison):
    def percent(value):
        return "—" if value is None else f"{value:.1%}"

    def cell(item, key):
        if key == "record":
            return f"{item['wins']}–{item['losses']}–{item['pushes']}" if item["settled_picks"] else "—"
        value = item[key]
        if key == "units":
            return "—" if value is None else f"{value:+.2f}u"
        if key in {"hit_rate", "break_even", "roi", "mean_ev"}:
            return percent(value)
        return str(value)

    lines = [f"### {title}", "", "| Metric | Main Line Over | 3-Point Buy-Down Over |", "|---|---:|---:|"]
    for key, name in (
        ("qualifying_picks", "Total qualifying picks"), ("priced_picks", "Priced picks"),
        ("settled_picks", "Settled picks"), ("record", "Record (W–L–P)"), ("hit_rate", "Actual hit rate"),
        ("break_even", "Mean price break-even"), ("mean_ev", "Mean model EV"),
        ("units", "Cumulative units"), ("roi", "ROI"),
    ):
        lines.append(f"| {name} | {cell(comparison['main'], key)} | {cell(comparison['alt'], key)} |")
    return "\n".join(lines) + "\n"
