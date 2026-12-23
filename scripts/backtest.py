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
    ap.add_argument("--weights", default="", help="numerology,money,strength, e.g. 34,33,33 (default: the app's defaults)")
    ap.add_argument("--rescore", action="store_true",
                    help="keep the replay database and its downloaded market trades; pick every game again with the current rules")
    args = ap.parse_args()

    label = f"{args.start}_to_{args.end}"
    db = ROOT / "data" / f"backtest_{label}.db"
    src = ROOT / "data" / "number_game.db"
    keep = args.resume or args.rescore
    if not keep or not db.exists():
        shutil.copy(src, db)
        keep = False
    os.environ["NG_DATABASE_URL"] = f"sqlite:///{db}"
    os.environ["NG_SCHEDULER"] = "0"

    from sqlmodel import Session, delete, select

    from app import jobs, picks
    from app.config import DEFAULT_WEIGHTS
    from app.db import Analysis, Game, Pick, engine, get_weights, init_db, set_weights

    init_db()
    with Session(engine) as s:
        if not keep:
            # Forget everything the app learned: picks and every saved market, leader and injury copy.
            s.exec(delete(Pick))
            s.exec(delete(Analysis))
            s.commit()
        w = dict(zip(("numerology", "money", "strength"), map(int, args.weights.split(",")))) if args.weights else DEFAULT_WEIGHTS
        set_weights(s, dict(w))  # the replay uses these, not whatever the app's Settings page last saved
        if keep and args.rescore:
            s.exec(delete(Pick))  # market trades saved by the replay (all from before each lock) stay
            s.commit()
        jobs.refresh_elo(s)  # each game's entry uses only games finished before it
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
            if not args.rescore:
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
            nxt = d.get("numerology_next") or {}
            na, nh = (nxt.get(g.away) or {}).get("raw", 0), (nxt.get(g.home) or {}).get("raw", 0)
            prob = (mk.get("prob") or {}) if mk.get("found") else {}
            rows.append({
                "sport": g.sport, "date": g.local_date, "game": f"{g.away} @ {g.home}",
                "score": f"{g.away_score}-{g.home_score}", "winner": actual, "pick": p.winner,
                "pick_total": p.winner_score, "other_total": p.loser_score, "low_confidence": p.low_confidence,
                "result": p.result, "favorite": p.favorite or "", "favorite_result": p.favorite_result or "",
                "numerology_lead": parts["numerology"], "money_lead": parts["money"], "strength_lead": parts["strength"],
                "markets": "+".join(mk.get("sources") or []), "market_usd": round(mk.get("cash_total") or 0),
                "followed_favorite": d["result"].get("followed_favorite", False),
                "pick_price": round(picks.pick_price(d, p.winner) or 0, 3),
                "value_usd": round(picks.pretend_value(p.result, picks.pick_price(d, p.winner)), 2),
                "favorite_value_usd": round(picks.pretend_value(p.favorite_result, picks.pick_price(d, p.favorite)), 2) if p.favorite else "",
                "numerology_v11_lead": "" if na == nh else (g.away if na > nh else g.home),
                "away_prob": round(prob.get(g.away, 0), 3) if prob else "",
                "numerology_v11_away": na, "numerology_v11_home": nh,
            })
    write_report(rows, label, args, weights, picks.settings.follow_favorite_at)


def write_report(rows: list[dict], label: str, args, weights: dict, follow_at: float) -> None:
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
    lines += ["", "## Pretend $100 a pick", "", "At the market's fair price when the pick locked. For entertainment: no money is involved.", "",
              "| | App's picks | Favorite every time |", "|---|---|---|"]
    for name, rs in groups:
        v = sum(r["value_usd"] for r in rs)
        fv = sum(r["favorite_value_usd"] for r in rs if r["favorite_value_usd"] != "")
        lines.append(f"| {name} | {'+' if v >= 0 else '-'}${abs(v):,.0f} | {'+' if fv >= 0 else '-'}${abs(fv):,.0f} |")
    lines += ["", "## By pick strength", "", "The market's win chance for the picked team when the pick was made.", "",
              "| | Very strong (80%+) | Strong (75–80%) | Others |", "|---|---|---|---|"]
    for name, rs in groups:
        vs = [r for r in rs if r["pick_price"] and r["pick_price"] >= 0.80]
        st = [r for r in rs if r["pick_price"] and 0.75 <= r["pick_price"] < 0.80]
        rest = [r for r in rs if not r["pick_price"] or r["pick_price"] < 0.75]
        lines.append(f"| {name} | {rec(vs) if vs else '–'} | {rec(st) if st else '–'} | {rec(rest) if rest else '–'} |")
    lines += ["", "## By confidence", "", "| | Normal | Low confidence |", "|---|---|---|"]
    for name, rs in groups:
        lines.append(f"| {name} | {rec([r for r in rs if not r['low_confidence']])} | {rec([r for r in rs if r['low_confidence']])} |")
    lines += ["", "## Which part of the score called winners", "",
              "When one team led a part of the score, how often did that team win? (Games where the part was even are left out.)", "",
              "| | Numerology | Numerology 1.1 (not counted yet) | Money | Team strength |", "|---|---|---|---|---|"]
    for name, rs in groups:
        lines.append(f"| {name} | {lead(rs, 'numerology')} | {lead(rs, 'numerology_v11')} | {lead(rs, 'money')} | {lead(rs, 'strength')} |")
    followed = [r for r in rows if r["followed_favorite"]]
    if followed:
        lines += ["", f"The follow-the-favorite rule changed {len(followed)} picks; those went {rec(followed)}."]
    against = [r for r in rows if r["favorite"] and r["pick"] != r["favorite"]]
    lines += ["", "## Picks against the favorite", "", f"{len(against)} picks went against the market favorite: {rec(against)}.", ""]
    no_mk = sum(not r["markets"] for r in rows)
    lines += ["## Notes", "",
              f"- Weights: numerology {weights['numerology']}, money {weights['money']}, team strength {weights['strength']}."
              + (f" The pick follows the favorite when the markets give it {follow_at:.0%} or more." if follow_at else ""),
              "- Numerology 1.1 adds team name numbers, key players' life path numbers and the Chinese zodiac. It is shown here but not counted in the picks.",
              f"- {no_mk} games had no Polymarket or Kalshi market; those used the line only (NFL) or no market data (NBA).",
              f"- Money flow used up to {args.pages:,}k of the newest trades per market before the lock.",
              "- NBA: team leaders are rebuilt from box scores of earlier games. Injury reports weren't saved before these games, so NBA picks here have none.",
              "- For entertainment. Numerology does not predict outcomes.", ""]
    (out / f"backtest_{label}.md").write_text("\n".join(lines))
    print("\n".join(lines))
    print(f"\nwrote reports/backtest_{label}.md and .csv")


if __name__ == "__main__":
    main()
