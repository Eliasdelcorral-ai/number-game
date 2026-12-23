"""Do big Polymarket/Kalshi trades predict winners better than the market price already does?

Uses the replay databases made by scripts/backtest.py (trades only up to each game's lock time).
For each money signal, it compares how often the team the signal favored won with the market's
own win chance for that team. A signal is worth more weight only if it beats the price.

  python scripts/whale_test.py data/backtest_2026-10-01_to_2026-10-31.db data/backtest_2026-11-01_to_2026-11-30.db
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SIGNALS = {
    "big": "More money in $10k+ trades",
    "flow": "More of the money overall",
    "lean": "Money share above ticket share (bigger bets than the crowd's)",
    "move": "Price moved toward the team in the 72 hours before",
}


def rows(db: str):
    c = sqlite3.connect(db)
    q = "select p.detail_json, g.away, g.home, g.away_score, g.home_score, p.sport from pick p join game g on g.id = p.game_id"
    for dj, a, h, asc, hsc, sport in c.execute(q):
        if asc == hsc:
            continue
        mk = json.loads(dj).get("markets") or {}
        if not mk.get("found") or not mk.get("prob"):
            continue
        yield {"a": a, "h": h, "winner": a if asc > hsc else h, "sport": sport, "mk": mk}


def side(sig: str, r: dict, min_usd: float):
    mk, a, h = r["mk"], r["a"], r["h"]
    if sig == "big":
        big = {a: 0.0, h: 0.0}
        for t in mk.get("big_trades") or []:
            if t.get("team") in big:
                big[t["team"]] += t.get("usd", 0)
        if max(big.values()) < min_usd or big[a] == big[h]:
            return None
        return a if big[a] > big[h] else h
    f = mk.get("flow") or {}
    if a not in f or h not in f or (f[a]["usd"] + f[h]["usd"]) < min_usd:
        return None
    if sig == "flow":
        return None if f[a]["money_pct"] == 50 else a if f[a]["money_pct"] > 50 else h
    if sig == "lean":
        d = f[a]["money_pct"] - f[a]["ticket_pct"]
        return None if abs(d) < 5 else a if d > 0 else h
    if sig == "move":
        mv = (mk.get("move") or {}).get(a)
        return None if mv is None or abs(mv) < 0.01 else a if mv > 0 else h
    return None


def report(dbs: list[str], min_usd: float = 0) -> list[str]:
    data = [r for db in dbs for r in rows(db)]
    lines = [f"| Signal | Games | Team won | Market said | Edge |", "|---|---|---|---|---|"]
    for sig, desc in SIGNALS.items():
        n = won = 0
        exp = 0.0
        for r in data:
            t = side(sig, r, min_usd)
            if not t:
                continue
            n += 1
            won += r["winner"] == t
            exp += r["mk"]["prob"][t]
        if n:
            lines.append(f"| {desc} | {n} | {won / n:.1%} | {exp / n:.1%} | {100 * (won / n - exp / n):+.1f} pts |")
        else:
            lines.append(f"| {desc} | 0 | – | – | – |")
    return lines


def main() -> None:
    dbs = sys.argv[1:] or sorted(str(p) for p in (ROOT / "data").glob("backtest_*.db"))
    out = ["# Whale test", "", "Replays: " + ", ".join(Path(d).stem.replace("backtest_", "") for d in dbs), "",
           "\"Team won\" is how often the team a signal favored won. \"Market said\" is the market's own average win "
           "chance for those teams at lock time. A positive edge means the signal knew something the price didn't.", "",
           "## All games", ""] + report(dbs) + ["", "## Games with $25,000+ traded", ""] + report(dbs, 25_000)
    print("\n".join(out))
    (ROOT / "reports" / "whale_test.md").write_text("\n".join(out) + "\n")


if __name__ == "__main__":
    main()
