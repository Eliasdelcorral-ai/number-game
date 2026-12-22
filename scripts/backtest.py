"""Replay a past stretch of games as if live, then grade every pick.

Each game is picked with only what was known at its lock time (15 minutes before start):
records and streaks from earlier games, Polymarket and Kalshi trades and prices up to the lock,
and (NFL) the schedule's line, that week's injury report and earlier weeks' stats. Nothing saved
after the game is used. Runs on a separate copy of the database, so the app's own record is untouched.

  python scripts/backtest.py --start 2026-11-01 --end 2026-11-30
"""

from __future__ import annotations

import argparse
import csv
import os
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", required=True)
    ap.add_argument("--end", required=True)
    ap.add_argument("--sports", default="nfl,nba")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--pages", type=int, default=8, help="max pages of 1,000 trades per market (newest before the lock)")
    ap.add_argument("--resume", action="store_true", help="keep the replay database and skip games already picked")
    args = ap.parse_args()

    label = f"{args.start}_to_{args.end}"
    db = ROOT / "data" / f"backtest_{label}.db"
    src = ROOT / "data" / "number_game.db"
    if not args.resume or not db.exists():
        shutil.copy(src, db)
    os.environ["NG_DATABASE_URL"] = f"sqlite:///{db}"
    os.environ["NG_SCHEDULER"] = "0"

    from sqlmodel import Session, delete, select

    from app import jobs, picks
    from app.db import Analysis, Game, Pick, engine, get_weights, init_db

    init_db()
    with Session(engine) as s:
        if not args.resume:
            # Forget everything the app learned: picks and every saved market, leader and injury copy.
            s.exec(delete(Pick))
            s.exec(delete(Analysis))
            s.commit()
        sports = args.sports.split(",")
        games = s.exec(
            select(Game).where(Game.sport.in_(sports), Game.local_date >= args.start, Game.local_date <= args.end).order_by(Game.kickoff)
        ).all()
        games = [g for g in games if g.is_final]
        done = {p.game_id for p in s.exec(select(Pick)).all()}
    todo = [g.id for g in games if g.id not in done]
    print(f"{len(games)} finished games ({', '.join(f'{sp}: {sum(g.sport == sp for g in games)}' for sp in sports)}); {len(todo)} to replay")

    def replay(gid: str) -> str:
        with Session(engine) as s:
            g = s.get(Game, gid)
            cutoff = g.kickoff - picks.timedelta(minutes=picks.settings.lock_minutes_before)
            jobs.refresh_markets(s, g, cutoff=picks._aware(cutoff), max_pages=args.pages)
            p = picks.lock_pick(s, g, backtest=True)
            return f"{gid}: {p.winner}{' (low)' if p.low_confidence else ''}"

    t0 = time.time()
    with ThreadPoolExecutor(args.workers) as pool:
        futs = {pool.submit(replay, gid): gid for gid in todo}
        for i, f in enumerate(as_completed(futs), 1):
            try:
                msg = f.result()
            except Exception as exc:  # keep going; report at the end
                msg = f"{futs[f]}: FAILED {type(exc).__name__}: {exc}"
            if i % 10 == 0 or "FAILED" in msg:
                print(f"[{i}/{len(todo)} {time.time() - t0:.0f}s] {msg}", flush=True)

    with Session(engine) as s:
        picks.grade_picks(s)
        weights = get_weights(s)
        rows = []
        for g in games:
            p = picks.get_pick(s, g.id)
            if not p or not p.result:
                continue
            d = p.detail
            sc = d["result"]["scores"]
            actual = g.home if g.home_score > g.away_score else g.away if g.away_score > g.home_score else "TIE"
            parts = {}
            for part in ("numerology", "money", "strength"):
                a, h = sc[g.away][part], sc[g.home][part]
                parts[part] = "" if a == h else (g.away if a > h else g.home)
            mk = d.get("markets") or {}
            rows.append({
                "sport": g.sport, "date": g.local_date, "game": f"{g.away} @ {g.home}",
                "score": f"{g.away_score}-{g.home_score}", "winner": actual, "pick": p.winner,
                "pick_total": p.winner_score, "other_total": p.loser_score, "low_confidence": p.low_confidence,
                "result": p.result, "favorite": p.favorite or "", "favorite_result": p.favorite_result or "",
                "numerology_lead": parts["numerology"], "money_lead": parts["money"], "strength_lead": parts["strength"],
                "markets": "+".join(mk.get("sources") or []), "market_usd": round(mk.get("cash_total") or 0),
            })
    write_report(rows, label, args, weights)


def write_report(rows: list[dict], label: str, args, weights: dict) -> None:
    out = ROOT / "reports"
    out.mkdir(exist_ok=True)
    with open(out / f"backtest_{label}.csv", "w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)

    def rec(rs: list[dict], key: str = "result") -> str:
        wins = sum(r[key] == "W" for r in rs)
        losses = sum(r[key] == "L" for r in rs)
        pushes = sum(r[key] == "P" for r in rs)
        rate = f"{100 * wins / (wins + losses):.1f}%" if wins + losses else "–"
        return f"{wins}-{losses}" + (f"-{pushes}" if pushes else "") + f" ({rate})"

    def lead(rs: list[dict], part: str) -> str:
        decided = [r for r in rs if r[f"{part}_lead"] and r["winner"] != "TIE"]
        won = sum(r[f"{part}_lead"] == r["winner"] for r in decided)
        return f"{won}-{len(decided) - won} ({100 * won / len(decided):.1f}%)" if decided else "–"

    lines = [f"# Backtest: {args.start} to {args.end}", "",
             "Every finished game replayed as if live: picked with only what was known 15 minutes before start, then graded.",
             "", "| | Games | Pick record | Always-the-favorite record |", "|---|---|---|---|"]
    groups = [("All", rows)] + [(sp.upper(), [r for r in rows if r["sport"] == sp]) for sp in sorted({r["sport"] for r in rows})]
    for name, rs in groups:
        fav = [r for r in rs if r["favorite_result"]]
        lines.append(f"| {name} | {len(rs)} | {rec(rs)} | {rec(fav, 'favorite_result')} |")
    lines += ["", "## By confidence", "", "| | Normal | Low confidence |", "|---|---|---|"]
    for name, rs in groups:
        lines.append(f"| {name} | {rec([r for r in rs if not r['low_confidence']])} | {rec([r for r in rs if r['low_confidence']])} |")
    lines += ["", "## Which part of the score called winners", "",
              "When one team led a part of the score, how often did that team win? (Games where the part was even are left out.)", "",
              "| | Numerology | Money | Team strength |", "|---|---|---|---|"]
    for name, rs in groups:
        lines.append(f"| {name} | {lead(rs, 'numerology')} | {lead(rs, 'money')} | {lead(rs, 'strength')} |")
    against = [r for r in rows if r["favorite"] and r["pick"] != r["favorite"]]
    lines += ["", "## Picks against the favorite", "", f"{len(against)} picks went against the market favorite: {rec(against)}.", ""]
    no_mk = sum(not r["markets"] for r in rows)
    lines += ["## Notes", "",
              f"- Weights: numerology {weights['numerology']}, money {weights['money']}, team strength {weights['strength']}.",
              f"- {no_mk} games had no Polymarket or Kalshi market; those used the line only (NFL) or no market data (NBA).",
              f"- Money flow used up to {args.pages:,}k of the newest trades per market before the lock.",
              "- NBA: team leaders and injury reports weren't saved before these games, so NBA numerology here uses records and streaks only, and no injuries.",
              "- For entertainment. Numerology does not predict outcomes.", ""]
    (out / f"backtest_{label}.md").write_text("\n".join(lines))
    print("\n".join(lines))
    print(f"\nwrote reports/backtest_{label}.md and .csv")


if __name__ == "__main__":
    main()
