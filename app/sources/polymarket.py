"""Polymarket (free, no key): market price, price movement, money flow and the biggest trades.

Every Polymarket trade is public and timestamped, so a trade is its own source (a link to the
transaction), and a pick for a past game can use only trades made before kickoff.

APIs used (all public, read-only):
  Gamma  https://gamma-api.polymarket.com  /events, /events/slug/{slug}   find the game's market
  Data   https://data-api.polymarket.com   /v2/trades?condition_id=<id>    individual trades
  Data   https://data-api.polymarket.com   /v2/prices-history?token_id=<t> price over time
(The v1 Data API and CLOB /prices-history were retired by Polymarket in 2026.)
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Optional

import httpx

from ..sports.base import nickname, teams as sport_teams
from .markets import FLOW_WINDOW_HOURS, TradeBook, bet_label, normalize

log = logging.getLogger(__name__)

GAMMA = "https://gamma-api.polymarket.com"
DATA = "https://data-api.polymarket.com"

MAX_TRADE_PAGES = 40  # 1,000 trades a page, newest first

Getter = Callable[[str, dict[str, Any]], Any]


class PolymarketError(RuntimeError):
    pass


def http_get(url: str, params: dict[str, Any]) -> Any:
    try:
        resp = httpx.get(url, params=params, timeout=20, headers={"User-Agent": "NumberGame/0.1"})
    except httpx.HTTPError as exc:
        raise PolymarketError(f"could not reach Polymarket: {exc}") from exc
    if resp.status_code == 404:
        return None
    if resp.status_code != 200:
        raise PolymarketError(f"Polymarket returned {resp.status_code} for {url}")
    return resp.json()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _json_list(v: Any) -> list:
    if isinstance(v, list):
        return v
    if isinstance(v, str) and v:
        try:
            out = json.loads(v)
            return out if isinstance(out, list) else []
        except json.JSONDecodeError:
            return []
    return []


def team_for(text: str, teams: tuple[str, str], sport: str = "nfl") -> Optional[str]:
    """Map a Polymarket outcome or title fragment to one of the two team codes."""
    t = (text or "").lower()
    names = sport_teams(sport)
    for code in teams:
        name = names.get(code, code)
        nick = nickname(code, sport).lower()
        if t == code.lower() or nick in t or name.lower() in t:
            return code
    return None


# ---------------------------------------------------------------------------
# Finding the game's market
# ---------------------------------------------------------------------------


@dataclass
class GameMarket:
    event_slug: str
    title: str
    question: str
    condition_id: str
    outcomes: list[str]
    token_ids: list[str]
    prices: list[float]
    volume: float
    teams: dict[str, str]  # outcome -> team code

    @property
    def url(self) -> str:
        return f"https://polymarket.com/event/{self.event_slug}"

    def token_for(self, team: str) -> Optional[str]:
        for outcome, tok in zip(self.outcomes, self.token_ids):
            if self.teams.get(outcome) == team:
                return tok
        return None


def _slug_guesses(away: str, home: str, local_date: str, kickoff: datetime, sport: str = "nfl") -> list[str]:
    """Polymarket game slugs are <sport>-<away>-<home>-<date>. NFL uses the UTC kickoff date
    (nfl-hou-phi-2026-12-25 for 8:15 PM ET on the 24th); NBA uses the local date. Try both."""
    a, h = away.lower(), home.lower()
    utc = _aware(kickoff).strftime("%Y-%m-%d")
    dates = [utc, local_date] if sport == "nfl" else [local_date, utc]
    return [f"{sport}-{a}-{h}-{d}" for d in dict.fromkeys(dates)]


def _pick_moneyline(event: dict, teams: tuple[str, str], sport: str = "nfl") -> Optional[GameMarket]:
    best = None
    for m in event.get("markets") or []:
        outcomes = [str(o) for o in _json_list(m.get("outcomes"))]
        if len(outcomes) != 2:
            continue
        mapping = {o: team_for(o, teams, sport) for o in outcomes}
        if set(mapping.values()) != set(teams):
            continue  # not a "which team wins" market (e.g. Yes/No props, totals)
        q = (m.get("question") or "").lower()
        if "spread" in q or "o/u" in q or "half" in q or "quarter" in q:
            continue
        market = GameMarket(
            event_slug=event.get("slug") or "",
            title=event.get("title") or m.get("question") or "",
            question=m.get("question") or "",
            condition_id=m.get("conditionId") or "",
            outcomes=outcomes,
            token_ids=[str(t) for t in _json_list(m.get("clobTokenIds"))],
            prices=[float(p) for p in _json_list(m.get("outcomePrices"))],
            volume=float(m.get("volumeNum") or m.get("volume") or 0),
            teams=mapping,
        )
        if (m.get("sportsMarketType") or "").lower() == "moneyline":
            return market
        if best is None or market.volume > best.volume:
            best = market
    return best


def find_game_market(
    away: str, home: str, local_date: str, kickoff: datetime, get: Getter = http_get, sport: str = "nfl"
) -> Optional[GameMarket]:
    teams = (away, home)
    for slug in _slug_guesses(away, home, local_date, kickoff, sport):
        event = get(f"{GAMMA}/events/slug/{slug}", {})
        if isinstance(event, dict) and event:
            found = _pick_moneyline(event, teams, sport)
            if found:
                return found
    # Fall back to scanning NFL events around kickoff and matching both team names in the title.
    kickoff = _aware(kickoff)
    for closed in ("false", "true"):
        events = get(
            f"{GAMMA}/events",
            {
                "tag_slug": sport,
                "closed": closed,
                "limit": 500,
                "end_date_min": (kickoff - timedelta(days=3)).strftime("%Y-%m-%dT%H:%M:%SZ"),
                "end_date_max": (kickoff + timedelta(days=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
        ) or []
        for ev in events:
            title = (ev.get("title") or "").lower()
            if all(nickname(c, sport).lower() in title for c in teams):
                found = _pick_moneyline(ev, teams, sport)
                if found:
                    return found
    return None


# ---------------------------------------------------------------------------
# Trades, money flow, price movement
# ---------------------------------------------------------------------------


def fetch_trades(
    condition_id: str,
    cutoff: Optional[datetime],
    get: Getter = http_get,
    window_hours: float = FLOW_WINDOW_HOURS,
    stop_before: Optional[float] = None,
    max_pages: int = MAX_TRADE_PAGES,
) -> tuple[list[dict], bool]:
    """Trades in the `window_hours` before `cutoff` (default now). The API has no time filter and
    returns newest first, so page back until the window start (or `stop_before`, for a live
    refresh that already has the older trades). Returns (trades, complete)."""
    end = _aware(cutoff).timestamp() if cutoff else datetime.now(timezone.utc).timestamp()
    start = end - window_hours * 3600
    stop = max(start, stop_before or start)
    out: list[dict] = []
    complete = False
    params: dict[str, Any] = {"condition_id": condition_id, "limit": 1000}
    for _ in range(max_pages):
        resp = get(f"{DATA}/v2/trades", params) or {}
        rows = resp.get("data") or []
        out.extend(rows)
        cursor = (resp.get("pagination") or {}).get("next_cursor")
        oldest = min((float(t.get("timestamp") or 0) for t in rows), default=0)
        if not cursor or not rows or oldest < stop:
            complete = True
            break
        params = {"condition_id": condition_id, "limit": 1000, "cursor": cursor}
    window = [t for t in out if start <= float(t.get("timestamp") or 0) < end]
    return window, complete


def _trade_view(t: dict, market: GameMarket) -> Optional[dict]:
    outcome = str(t.get("outcome") or "")
    team = market.teams.get(outcome)
    if not team:
        return None
    other = next(c for c in market.teams.values() if c != team)
    side = (t.get("side") or "BUY").upper()
    usd = float(t.get("size") or 0) * float(t.get("price") or 0)
    on_team = team if side == "BUY" else other  # selling one side is money against it
    wallet = t.get("proxy_wallet") or t.get("proxyWallet") or ""
    name = t.get("name") or ""
    if name.lower().startswith("0x") and "-" in name:  # auto-generated "<wallet>-<number>" names
        name = ""
    who = name or t.get("pseudonym") or (wallet[:6] + "…" + wallet[-4:] if wallet else "unknown")
    tx = t.get("transaction_hash") or t.get("transactionHash") or ""
    return {
        "source": "Polymarket",
        "id": f"{tx}:{t.get('token_id') or t.get('asset') or ''}:{wallet}:{t.get('size')}:{t.get('price')}:{t.get('timestamp')}",
        "team": on_team,
        "outcome": outcome,
        "side": side,
        "usd": round(usd, 2),
        "price": float(t.get("price") or 0),
        "timestamp": int(float(t.get("timestamp") or 0)),
        "trader": who,
        "wallet": wallet,
        "profile_url": f"https://polymarket.com/profile/{wallet}" if wallet else "",
        "source_url": f"https://polygonscan.com/tx/{tx}" if tx else market.url,
        "label": bet_label(usd),
    }


def price_history(token_id: str, cutoff: Optional[datetime], get: Getter = http_get) -> list[tuple[int, float]]:
    data = get(f"{DATA}/v2/prices-history", {"token_id": token_id, "interval": "max"}) or {}
    pts = [(int(p["timestamp"]), float(p["price"])) for p in data.get("data", []) if "timestamp" in p and "price" in p]
    if cutoff is not None:
        ts = _aware(cutoff).timestamp()
        pts = [p for p in pts if p[0] < ts]
    return sorted(pts)


def game_snapshot(
    away: str,
    home: str,
    local_date: str,
    kickoff: datetime,
    *,
    cutoff: Optional[datetime] = None,
    get: Getter = http_get,
    cache: Optional[dict] = None,
    sport: str = "nfl",
    max_pages: Optional[int] = None,
) -> dict[str, Any]:
    """Everything the app uses from Polymarket for one game, as of `cutoff` (default: now).

    `cache` (live mode only, cutoff None) keeps the market and the trades already seen between
    calls, so a refresh only pages through trades newer than the last one."""
    now = datetime.now(timezone.utc)
    out: dict[str, Any] = {"source": "Polymarket", "found": False, "fetched_at": now.isoformat(), "cutoff": cutoff.isoformat() if cutoff else None}
    if cutoff is not None:
        cache = None
    try:
        market = (cache or {}).get("market") or find_game_market(away, home, local_date, kickoff, get, sport)
        if not market:
            out["note"] = "No Polymarket market found for this game."
            return out
        if cache is not None:
            cache["market"] = market
        out.update(found=True, url=market.url, title=market.title, question=market.question, volume=market.volume, volume_unit="usd")

        # Price now (or at cutoff) and where it started, from the price history.
        prob, open_prob = {}, {}
        for team in (away, home):
            tok = market.token_for(team)
            hist = price_history(tok, cutoff, get) if tok else []
            if hist:
                open_prob[team], prob[team] = hist[0][1], hist[-1][1]
        if not prob and market.prices and cutoff is None:
            prob = {market.teams[o]: p for o, p in zip(market.outcomes, market.prices)}
        if p := normalize(prob, away, home):
            out["prob"] = p
        if (o := normalize(open_prob, away, home)) and p:
            out["open_prob"] = o
            out["move"] = {t: p[t] - o[t] for t in (away, home)}

        # Money flow: share of trades ("tickets") and of dollars on each team.
        end = (_aware(cutoff) if cutoff else now).timestamp()
        start = end - FLOW_WINDOW_HOURS * 3600
        book: TradeBook = (cache or {}).get("book") or TradeBook()
        stop_before = (book.newest - 60) if book.newest else None
        trades, complete = fetch_trades(market.condition_id, cutoff, get, stop_before=stop_before, max_pages=max_pages or MAX_TRADE_PAGES)
        for t in sorted(trades, key=lambda t: float(t.get("timestamp") or 0)):
            if (v := _trade_view(t, market)) and start <= v["timestamp"] < end:
                book.add(v)
        book.complete = book.complete and complete
        book.prune(start)
        if cache is not None:
            cache["book"] = book
        out["flow_window_hours"] = FLOW_WINDOW_HOURS
        out["flow_complete"] = book.complete
        out.update(book.summary(start, end, away, home))
    except PolymarketError as exc:
        out["error"] = str(exc)
    return out
