"""Quota-limited pregame DraftKings and FanDuel snapshots."""

from datetime import datetime, timedelta, timezone
import json
from math import isfinite
import os
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import Request, urlopen

from model import ET, instant, number, read_csv
from slate_report import TEAM_NAMES

BASE = "https://api.the-odds-api.com/v4"
NBA = "sports/basketball_nba"
BOOKS = {"draftkings": "dk", "fanduel": "fd"}
RESERVE = 10


class OddsClient:
    def __init__(self):
        self.key = os.environ.get("ODDS_API_KEY", "").strip()
        self.remaining = None
        self.spent = 0
        self.attempted_alternates = 0
        self.status = "NO_KEY" if not self.key else "UNAVAILABLE"

    def request(self, endpoint, **params):
        params.update(regions="us", bookmakers="fanduel,draftkings")
        url = f"{BASE}/{endpoint}?{urlencode(dict(apiKey=self.key, **params))}"
        try:
            with urlopen(Request(url, headers={"Accept": "application/json"}), timeout=12) as response:
                self.remaining = int(response.headers["x-requests-remaining"])
                self.spent += int(response.headers.get("x-requests-last", "0"))
                return json.load(response)
        except HTTPError as error:
            self.status = f"HTTP_{error.code}"
            self.remaining = None
        except (OSError, ValueError, KeyError, TypeError):
            self.status = "UNAVAILABLE"
        return None

    def can_spend(self):
        return self.remaining is not None and self.remaining > RESERVE

    def totals(self, day):
        if not self.key or self.request("sports") is None:
            return []
        if not self.can_spend():
            self.status = "LOW_QUOTA"
            return []
        start = datetime.combine(day, datetime.min.time(), ET)
        end = datetime.combine(day + timedelta(days=1), datetime.min.time(), ET)
        utc = lambda t: t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        rows = self.request(f"{NBA}/odds", markets="totals,spreads",
                            oddsFormat="american", commenceTimeFrom=utc(start), commenceTimeTo=utc(end))
        if isinstance(rows, list):
            self.status = "OK"
            return rows
        return []

    def alternates(self, event_id):
        if not self.can_spend():
            return None
        self.attempted_alternates += 1
        return self.request(f"{NBA}/events/{quote(event_id, safe='')}/odds",
                            markets="alternate_totals", oddsFormat="american")

    def summary(self):
        return dict(status=self.status, remaining=self.remaining, credits_used=self.spent,
                    alternate_requests=self.attempted_alternates)


def quote_prices(book, market_key, now, targets=None):
    selections = set()
    prices = {}
    for market in book.get("markets", []):
        if market.get("key") != market_key:
            continue
        observed = market.get("last_update") or book.get("last_update")
        try:
            stamp = instant(observed) if observed else None
        except ValueError:
            continue
        if stamp is None or not timedelta(0) <= now - stamp <= timedelta(minutes=25):
            continue
        for outcome in market.get("outcomes", []):
            side = outcome.get("name")
            try:
                line = number(outcome, "point")
                price = number(outcome, "price")
            except (ValueError, TypeError):
                continue
            if (side not in {"Over", "Under"} or line is None or not 0 < line < 400
                    or price is None or not isfinite(price) or abs(price) < 100 or price != int(price)):
                continue
            if targets is not None and targets.get(side) != line:
                continue
            selections.add((side, line))
            prices[side, line] = (line, int(price), stamp.isoformat())
    if targets is None:
        over = {line for side, line in selections if side == "Over"}
        under = {line for side, line in selections if side == "Under"}
        if not over or over != under or len(over) != 1:
            return {}
    return {side: prices[side, line] for side, line in selections}


def team_matches(name, abbreviation):
    nickname = TEAM_NAMES.get(abbreviation)
    return nickname is not None and (name == nickname or name.endswith(" " + nickname))


def home_spread(book, game, now):
    for market in book.get("markets", []):
        if market.get("key") != "spreads":
            continue
        stamp = market.get("last_update") or book.get("last_update")
        try:
            if not stamp or not timedelta(0) <= now - instant(stamp) <= timedelta(minutes=25):
                continue
            outcomes = {side: [number(item, "point") for item in market.get("outcomes", [])
                               if team_matches(item.get("name", ""), game[side])]
                        for side in ("home", "away")}
            home, away = outcomes["home"], outcomes["away"]
            if len(home) == len(away) == 1 and home[0] is not None and away[0] is not None \
                    and isfinite(home[0]) and home[0] == -away[0]:
                return home[0]
        except (ValueError, TypeError):
            continue
    return None


def restore_verified_openers(games, state, day, prior_dir):
    """Reuse only explicitly attributed, earlier DraftKings opening quotes."""
    prior_rows = {}
    for path in sorted(prior_dir.rglob("daily_market_log.csv")) if prior_dir and prior_dir.exists() else []:
        for row in read_csv(path):
            captured = row.get("dk_main_captured_utc")
            opening = number(row, "dk_log_open")
            attribution = row.get("dk_open_source", "")
            legacy_espn = not attribution and row.get("dk_main_market_source") == "ESPN DraftKings scoreboard"
            if (opening is None or not captured or row.get("dk_line_type") != "PREGAME_SNAPSHOT"
                    or not (attribution.startswith("ESPN DraftKings opener") or legacy_espn)
                    or instant(captured) >= instant(row["tip_et"])):
                continue
            prior_rows.setdefault(row["game_id"], row)

    for game in games:
        if game["home_points"] or instant(game["tip_utc"]).astimezone(ET).date() != day:
            continue
        key = game["game_id"]
        if number(game, "dk_pregame_open") is not None:
            state.setdefault(key, {})["verified_dk_open"] = dict(
                line=number(game, "dk_pregame_open"),
                over=number(game, "dk_pregame_open_over_price"),
                under=number(game, "dk_pregame_open_under_price"),
            )
            continue
        saved = state.get(key, {}).get("verified_dk_open")
        prior = prior_rows.get(key)
        if saved is None and prior:
            saved = dict(line=number(prior, "dk_log_open"), over=number(prior, "dk_open_over_price"),
                         under=number(prior, "dk_open_under_price"))
            state.setdefault(key, {})["verified_dk_open"] = saved
        if saved:
            game.update(dk_pregame_open=saved["line"], dk_pregame_open_over_price=saved["over"],
                        dk_pregame_open_under_price=saved["under"],
                        dk_pregame_open_source="ESPN DraftKings opener · prior snapshot")


def apply_main(games, events, day, state, *, now=None):
    now = now or datetime.now(timezone.utc)
    matches = {}
    for game in games:
        tip = instant(game["tip_utc"])
        if game["home_points"] or tip <= now or tip.astimezone(ET).date() != day:
            continue
        key = game["game_id"]
        for prefix in BOOKS.values():
            opening = state.get(key, {}).get(prefix)
            if not opening:
                continue
            game.update({f"{prefix}_first_observed": opening["line"], f"{prefix}_first_over_price": opening["over"],
                         f"{prefix}_first_under_price": opening["under"], f"{prefix}_first_observed_utc": opening["observed_at"]})
        match = [
            event for event in events
            if team_matches(event.get("away_team", ""), game["away"])
            and team_matches(event.get("home_team", ""), game["home"])
            and event.get("commence_time")
            and abs(instant(event["commence_time"]) - tip) <= timedelta(minutes=20)
        ]
        if len(match) != 1 or not match[0].get("id"):
            continue
        event = match[0]
        for book in event.get("bookmakers", []):
            prefix = BOOKS.get(book.get("key"))
            if prefix is None:
                continue
            spread = home_spread(book, game, now)
            if spread is not None and (prefix == "dk" or game.get("home_spread") is None):
                game["home_spread"] = spread
            prices = quote_prices(book, "totals", now)
            if not prices:
                continue
            matches[key] = (game, str(event["id"]))
            line, over, timestamp = prices["Over"]
            _, under, _ = prices["Under"]
            opening = state.setdefault(key, {}).setdefault(prefix, dict(line=line, over=over, under=under,
                                                                         observed_at=timestamp))
            game.update({f"{prefix}_api_current": line, f"{prefix}_api_over_price": over,
                         f"{prefix}_api_under_price": under, f"{prefix}_api_observed_utc": timestamp,
                         f"{prefix}_first_observed": opening["line"], f"{prefix}_first_over_price": opening["over"],
                         f"{prefix}_first_under_price": opening["under"],
                         f"{prefix}_first_observed_utc": opening["observed_at"]})
            if prefix == "dk":
                game.update(dk_pregame_current=line, dk_pregame_main_over_price=over,
                            dk_pregame_capture_utc=now.isoformat(), dk_pregame_market_source="The Odds API")
            else:
                game["report_fd_total"] = line
    return matches


def apply_alternates(client, matches, qualifying):
    offers = {}
    for key in qualifying:
        if key not in matches or not client.can_spend():
            continue
        game, event_id = matches[key]
        tip = instant(game["tip_utc"])
        if datetime.now(timezone.utc) >= tip:
            continue
        payload = client.alternates(event_id)
        now = datetime.now(timezone.utc)
        if not isinstance(payload, dict) or str(payload.get("id")) != event_id or now >= tip:
            continue
        for book in payload.get("bookmakers", []):
            prefix = BOOKS.get(book.get("key"))
            if prefix is None:
                continue
            line = number(game, f"{prefix}_api_current")
            if line is None:
                continue
            prices = quote_prices(book, "alternate_totals", now, {"Over": line - 3, "Under": line + 3})
            for side, (target, price, observed) in prices.items():
                field = f"{prefix}_api_alt_{side.lower()}"
                game.update({f"{field}_line": target, f"{field}_price": price, f"{field}_observed_utc": observed})
                if prefix == "dk" and side == "Over":
                    offers[key] = dict(game_id=key, captured_utc=now.isoformat(), source="The Odds API · DraftKings",
                                       dk_alt_over_line=str(target), dk_alt_over_price=str(price), placed_stake="")
    return offers
