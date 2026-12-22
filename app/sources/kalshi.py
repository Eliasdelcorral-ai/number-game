"""Kalshi (free, no key): market price, price movement, money flow and the biggest trades.

Kalshi is a US-regulated exchange. Its market data is public, but trades are anonymous: each
trade has a size, price and time, never a trader. A trade's proof link is the public API record
of that trade.

APIs used (public, read-only), base https://api.elections.kalshi.com/trade-api/v2:
  /events/{event_ticker}                         the game's two markets, one per team
  /markets/trades?ticker=&min_ts=&max_ts=        individual trades, newest first, with a cursor
  /series/KXNFLGAME/markets/{t}/candlesticks     price over time (daily candles for the open)

Game events are named KXNFLGAME- / KXNBAGAME-<yy><MON><dd><AWAY><HOME>, by the local (ET) game date,
e.g. KXNFLGAME-26DEC24HOUPHI. Each market's ticker ends with its team code.
"""

from __future__ import annotations

import logging
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Optional

import httpx

from .markets import FLOW_WINDOW_HOURS, TradeBook, bet_label, normalize

log = logging.getLogger(__name__)

API = "https://api.elections.kalshi.com/trade-api/v2"
SERIES = {"nfl": "KXNFLGAME", "nba": "KXNBAGAME"}
MAX_TRADE_PAGES = 40  # per team market, 1,000 trades a page

# our code -> Kalshi code, where they differ
TO_KALSHI = {"nfl": {"JAX": "JAC", "LA": "LAR"}, "nba": {}}
FROM_KALSHI = {sp: {v: k for k, v in m.items()} for sp, m in TO_KALSHI.items()}

Getter = Callable[[str, dict[str, Any]], Any]


class KalshiError(RuntimeError):
    pass


def http_get(url: str, params: dict[str, Any]) -> Any:
    """GET with Kalshi's rate limit respected: on 429, wait for the reset and try again."""
    for attempt in range(8):
        try:
            resp = httpx.get(url, params=params, timeout=20, headers={"User-Agent": "NumberGame/0.1"})
        except httpx.HTTPError as exc:
            raise KalshiError(f"could not reach Kalshi: {exc}") from exc
        if resp.status_code == 429:
            try:
                wait = float(resp.headers.get("x-ratelimit-reset") or 1)
            except ValueError:
                wait = 1.0
            time.sleep(min(max(wait, 0.5), 10) + 0.2 * attempt)
            continue
        if resp.status_code == 404:
            return None
        if resp.status_code != 200:
            raise KalshiError(f"Kalshi returned {resp.status_code} for {url}")
        return resp.json()
    raise KalshiError("Kalshi kept saying too many requests; try again in a minute")


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def kcode(team: str, sport: str = "nfl") -> str:
    return TO_KALSHI.get(sport, {}).get(team, team)


def ncode(kalshi_code: str, sport: str = "nfl") -> str:
    return FROM_KALSHI.get(sport, {}).get(kalshi_code, kalshi_code)


def series(sport: str) -> str:
    return SERIES.get(sport, SERIES["nfl"])


def event_tickers(away: str, home: str, local_date: str, kickoff: datetime, sport: str = "nfl") -> list[str]:
    dates = [date.fromisoformat(local_date), _aware(kickoff).date()]
    out = []
    for d in dict.fromkeys(dates):
        stamp = f"{d:%y}{d.strftime('%b').upper()}{d:%d}"
        for a, h in ((away, home), (home, away)):
            out.append(f"{series(sport)}-{stamp}{kcode(a, sport)}{kcode(h, sport)}")
    return out


def find_event(
    away: str, home: str, local_date: str, kickoff: datetime, get: Getter = http_get, sport: str = "nfl"
) -> Optional[dict]:
    """The game's event with its two markets mapped to our team codes: {"ticker", "title", "markets": {team: market}}."""
    for ticker in event_tickers(away, home, local_date, kickoff, sport):
        data = get(f"{API}/events/{ticker}", {})
        if not data or not data.get("markets"):
            continue
        markets = {}
        for m in data["markets"]:
            team = ncode(str(m.get("ticker", "")).rsplit("-", 1)[-1], sport)
            if team in (away, home):
                markets[team] = m
        if len(markets) == 2:
            ev = data.get("event") or {}
            return {"ticker": ticker, "series": series(sport), "title": ev.get("title") or ticker, "markets": markets}
    return None


def fetch_trades(
    ticker: str, start_ts: int, end_ts: int, get: Getter = http_get, max_pages: int = MAX_TRADE_PAGES
) -> tuple[list[dict], bool]:
    """Trades on one market between start_ts and end_ts. Returns (trades, complete)."""
    out: list[dict] = []
    params: dict[str, Any] = {"ticker": ticker, "min_ts": start_ts, "max_ts": end_ts, "limit": 1000}
    for _ in range(max_pages):
        resp = get(f"{API}/markets/trades", params) or {}
        out.extend(resp.get("trades") or [])
        cursor = resp.get("cursor")
        if not cursor or not resp.get("trades"):
            return out, True
        params = {**params, "cursor": cursor}
    return out, False


def _ts(t: dict) -> int:
    s = str(t.get("created_time") or "")
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def trade_view(t: dict, market_team: str, other: str) -> Optional[dict]:
    """A Kalshi trade as money on a team. Taking "yes" on a team's market backs that team;
    taking "no" backs the other team."""
    count = float(t.get("count_fp") or t.get("count") or 0)
    yes = float(t.get("yes_price_dollars") or 0)
    no = float(t.get("no_price_dollars") or (1 - yes if yes else 0))
    side = (t.get("taker_side") or "yes").lower()
    on_team, price = (market_team, yes) if side == "yes" else (other, no)
    usd = count * price
    if usd <= 0:
        return None
    ts = _ts(t)
    ticker = t.get("ticker") or ""
    return {
        "source": "Kalshi",
        "team": on_team,
        "outcome": market_team,
        "side": "BUY" if side == "yes" else "BUY NO",
        "usd": round(usd, 2),
        "price": price,
        "contracts": count,
        "timestamp": ts,
        "trader": "anonymous",
        "wallet": "",
        "profile_url": "",
        "block_trade": bool(t.get("is_block_trade")),
        "source_url": f"{API}/markets/trades?ticker={ticker}&min_ts={ts}&max_ts={ts + 1}",
        "label": bet_label(usd),
        "id": t.get("trade_id") or f"{ticker}-{ts}-{count}-{yes}",
        "yes_price": yes,
        "market_team": market_team,
    }


def _open_price(ticker: str, open_time: str, end_ts: int, get: Getter, series_ticker: str = "KXNFLGAME") -> Optional[float]:
    """First daily close after the market opened (closes are None on days with no trades)."""
    try:
        start = int(datetime.fromisoformat(open_time.replace("Z", "+00:00")).timestamp())
    except (ValueError, AttributeError):
        start = end_ts - 21 * 86400
    data = get(f"{API}/series/{series_ticker}/markets/{ticker}/candlesticks", {"start_ts": start, "end_ts": end_ts, "period_interval": 1440}) or {}
    for c in data.get("candlesticks") or []:
        close = ((c.get("price") or {}).get("close_dollars"))
        if close is not None and int(c.get("end_period_ts") or 0) <= end_ts:
            return float(close)
    return None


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
    """Everything the app uses from Kalshi for one game, as of `cutoff` (default: now).

    `cache` (live mode only, cutoff None) keeps the event and the trades already seen between
    calls, so a refresh only asks Kalshi for trades newer than the last one."""
    now = datetime.now(timezone.utc)
    out: dict[str, Any] = {"source": "Kalshi", "found": False, "fetched_at": now.isoformat(), "cutoff": cutoff.isoformat() if cutoff else None}
    if cutoff is not None:
        cache = None
    try:
        ev = (cache or {}).get("event") or find_event(away, home, local_date, kickoff, get, sport)
        if not ev:
            out["note"] = "No Kalshi market found for this game."
            return out
        if cache is not None:
            cache["event"] = ev
        teams = {away: home, home: away}
        out.update(
            found=True,
            url=f"{API}/events/{ev['ticker']}",
            title=ev["title"],
            event_ticker=ev["ticker"],
            volume=sum(float(m.get("volume_fp") or m.get("volume") or 0) for m in ev["markets"].values()),
            volume_unit="contracts",
        )
        end_ts = int((_aware(cutoff) if cutoff else now).timestamp())
        start_ts = end_ts - FLOW_WINDOW_HOURS * 3600

        book: TradeBook = (cache or {}).get("book") or TradeBook()
        newest = (cache or {}).setdefault("newest", {}) if cache is not None else {}
        for team, m in ev["markets"].items():
            since = max(start_ts, newest[team] - 60) if newest.get(team) else start_ts
            rows, ok = fetch_trades(m["ticker"], since, end_ts, get, max_pages or MAX_TRADE_PAGES)
            book.complete = book.complete and ok
            for r in sorted(rows, key=_ts):
                v = trade_view(r, team, teams[team])
                if v and start_ts <= v["timestamp"] < end_ts:
                    book.add(v)
            if rows:
                newest[team] = max(_ts(r) for r in rows)
        book.prune(start_ts)
        if cache is not None:
            cache["book"] = book

        # Price: the last trade on each team's market (or the market's last price, live).
        prob, open_prob = {}, {}
        for team, m in ev["markets"].items():
            if team in book.last_price:
                prob[team] = book.last_price[team][1]
            elif cutoff is None and m.get("last_price_dollars") is not None:
                prob[team] = float(m["last_price_dollars"])
            op = (cache or {}).get("open", {}).get(team)
            if op is None:
                op = _open_price(m["ticker"], m.get("open_time") or "", end_ts, get, ev.get("series", series(sport)))
                if cache is not None and op is not None:
                    cache.setdefault("open", {})[team] = op
            if op is not None:
                open_prob[team] = op
        if p := normalize(prob, away, home):
            out["prob"] = p
        if (o := normalize(open_prob, away, home)) and p:
            out["open_prob"] = o
            out["move"] = {t: p[t] - o[t] for t in (away, home)}

        out["flow_window_hours"] = FLOW_WINDOW_HOURS
        out["flow_complete"] = book.complete
        out.update(book.summary(start_ts, end_ts, away, home))
    except KalshiError as exc:
        out["error"] = str(exc)
    return out
