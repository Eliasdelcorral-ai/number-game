"""Shared helpers for prediction-market data (Polymarket, Kalshi): money flow from individual
trades, and one combined view of every market for a game."""

from __future__ import annotations

from typing import Any

from ..config import BIG_BET_USD, WHALE_BET_USD

LARGE_TRADE_USD = 10_000  # trades this size and up are listed as "big money"
FLOW_WINDOW_HOURS = 72  # money flow counts trades from this many hours before the cutoff
LATEST_TRADES = 20  # trades kept for the live "latest trades" feed
LATEST_MIN_USD = 100  # ...counting only trades of at least this much, so the feed isn't $1 noise


def bet_label(usd: float) -> str:
    return "whale bet" if usd >= WHALE_BET_USD else "big bet" if usd >= BIG_BET_USD else ""


BUCKET_SECONDS = 300  # money flow is kept as 5-minute totals, not every trade


class TradeBook:
    """Running totals of a market's trades, cheap enough to keep in memory for every game:
    5-minute buckets of trades and dollars per team, every trade of $10,000+, the latest trades,
    and the last price on each market. Adding the same trade twice is a no-op."""

    def __init__(self) -> None:
        self.buckets: dict[int, dict[str, list[float]]] = {}
        self.big: dict[str, dict] = {}
        self.latest: list[dict] = []
        self.recent_ids: dict[str, int] = {}
        self.newest = 0
        self.last_price: dict[str, tuple[int, float]] = {}
        self.complete = True

    def add(self, v: dict) -> None:
        tid, ts = v["id"], v["timestamp"]
        if tid in self.recent_ids or tid in self.big:
            return
        if ts >= self.newest - 600:
            self.recent_ids[tid] = ts
        b = self.buckets.setdefault(ts - ts % BUCKET_SECONDS, {})
        cell = b.setdefault(v["team"], [0, 0.0])
        cell[0] += 1
        cell[1] += v["usd"]
        if v["usd"] >= LARGE_TRADE_USD:
            self.big[tid] = v
        if v["usd"] >= LATEST_MIN_USD and (len(self.latest) < LATEST_TRADES or ts > self.latest[-1]["timestamp"]):
            self.latest = sorted([*self.latest, v], key=lambda x: -x["timestamp"])[:LATEST_TRADES]
        mt = v.get("market_team")
        if mt and "yes_price" in v and ts >= self.last_price.get(mt, (0, 0.0))[0]:
            self.last_price[mt] = (ts, v["yes_price"])
        self.newest = max(self.newest, ts)

    def prune(self, start: float) -> None:
        self.buckets = {k: b for k, b in self.buckets.items() if k + BUCKET_SECONDS > start}
        self.big = {k: v for k, v in self.big.items() if v["timestamp"] >= start}
        self.recent_ids = {k: t for k, t in self.recent_ids.items() if t >= self.newest - 600}

    def summary(self, start: float, end: float, away: str, home: str) -> dict[str, Any]:
        tickets = {away: 0, home: 0}
        cash = {away: 0.0, home: 0.0}
        for k, b in self.buckets.items():
            if start - BUCKET_SECONDS < k < end:
                for team, (n, usd) in b.items():
                    tickets[team] += int(n)
                    cash[team] += usd
        n, total = sum(tickets.values()), sum(cash.values())
        out: dict[str, Any] = {"trades_counted": n, "cash_total": round(total, 2)}
        if n and total:
            out["flow"] = {
                t: {"ticket_pct": 100 * tickets[t] / n, "money_pct": 100 * cash[t] / total, "usd": round(cash[t], 2), "trades": tickets[t]}
                for t in (away, home)
            }
        big = sorted((v for v in self.big.values() if start <= v["timestamp"] < end), key=lambda v: -v["usd"])
        out["big_trades"] = big[:15]
        out["whales"] = [v for v in big if v["label"]]
        out["latest_trades"] = [v for v in self.latest if start <= v["timestamp"] < end]
        return out


def normalize(prob: dict[str, float], away: str, home: str) -> dict[str, float] | None:
    if away not in prob or home not in prob:
        return None
    total = prob[away] + prob[home]
    if total <= 0:
        return None
    return {away: prob[away] / total, home: prob[home] / total}


def combine(snaps: dict[str, dict | None], away: str, home: str) -> dict[str, Any]:
    """One view of every market that has this game. Prices are averaged, weighted by the dollars
    traded on each market; money flow adds up the dollars and trades from all of them."""
    ok = {name: s for name, s in snaps.items() if s and s.get("found")}
    out: dict[str, Any] = {"found": bool(ok), "sources": list(ok)}
    if not ok:
        return out
    teams = (away, home)

    def wavg(key: str) -> dict[str, float] | None:
        items = [(s[key], max(float(s.get("cash_total") or 0), 1.0)) for s in ok.values() if s.get(key)]
        if not items:
            return None
        tot = sum(w for _, w in items)
        return {t: sum(v[t] * w for v, w in items) / tot for t in teams}

    out["prob"] = wavg("prob")
    out["move"] = wavg("move")
    usd = {t: sum(s["flow"][t]["usd"] for s in ok.values() if s.get("flow")) for t in teams}
    trades = {t: sum(s["flow"][t]["trades"] for s in ok.values() if s.get("flow")) for t in teams}
    n, total = sum(trades.values()), sum(usd.values())
    out["trades_counted"] = n
    out["cash_total"] = round(total, 2)
    if n and total:
        out["flow"] = {
            t: {"ticket_pct": 100 * trades[t] / n, "money_pct": 100 * usd[t] / total, "usd": round(usd[t], 2), "trades": trades[t]}
            for t in teams
        }

    def tagged(key: str) -> list[dict]:
        return [{"source": name, **v} if "source" not in v else v for name, s in ok.items() for v in s.get(key) or []]

    out["big_trades"] = sorted(tagged("big_trades"), key=lambda v: -v["usd"])[:15]
    out["whales"] = sorted(tagged("whales"), key=lambda v: -v["usd"])
    out["latest_trades"] = sorted(tagged("latest_trades"), key=lambda v: -v["timestamp"])[:LATEST_TRADES]
    out["flow_window_hours"] = max((s.get("flow_window_hours") or FLOW_WINDOW_HOURS) for s in ok.values())
    out["flow_complete"] = all(s.get("flow_complete", True) for s in ok.values())
    out["cutoff"] = next((s["cutoff"] for s in ok.values() if s.get("cutoff")), None)
    out["fetched_at"] = max((s.get("fetched_at") or "") for s in ok.values())
    return out
