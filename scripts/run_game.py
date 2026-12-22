"""Analyse one game from the command line.

  python scripts/run_game.py 2026_15_NE_KC                 # upcoming: draft pick (+ --lock to lock it)
  python scripts/run_game.py 2026_15_SEA_PHI --backtest    # past game: pick as of kickoff, then grade
  python scripts/run_game.py "SEA PHI 2026-12-19" --patterns --money
  python scripts/run_game.py --explore 73
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from sqlmodel import Session, select  # noqa: E402

from app import jobs, picks  # noqa: E402
from app.config import DISCLAIMER, settings  # noqa: E402
from app.db import Game, engine, init_db  # noqa: E402
from app.sports import nfl  # noqa: E402


def find_game(session: Session, ref: str) -> Game:
    g = session.get(Game, ref)
    if g:
        return g
    teams = re.findall(r"\b[A-Z]{2,3}\b", ref.upper())
    day = re.search(r"\d{4}-\d{2}-\d{2}", ref)
    q = select(Game)
    if day:
        q = q.where(Game.local_date == day.group())
    for g in session.exec(q):
        if all(t in (g.home, g.away) for t in teams):
            return g
    raise SystemExit(f"No game matches {ref!r}")


def print_claims(payload: dict) -> None:
    for c in payload["claims"]:
        mark = "✓" if c["status"] == "verified" else "✗ UNVERIFIED"
        print(f"  • {c['text']}\n      {mark} {c['source_url']}  ({c['note']})")
    for n in payload.get("numerology", []):
        print(f"  • {n}  [computed]")
    if payload.get("error"):
        print(f"  ! {payload['error']}")
    u = payload.get("usage") or {}
    print(f"  ({len(payload['claims'])} claims, {u.get('web_searches', 0)} searches, "
          f"{u.get('input_tokens', 0):,} in / {u.get('output_tokens', 0):,} out tokens, model {payload.get('model')})")


def print_market(name: str, pm: dict) -> None:
    print(f"{name}:")
    if pm.get("error"):
        print(f"  ! {pm['error']}")
        return
    if not pm.get("found"):
        print(f"  {pm.get('note', 'no market found')}")
        return
    unit = "contracts" if pm.get("volume_unit") == "contracts" else "$"
    vol = f"{pm.get('volume', 0):,.0f} contracts" if unit == "contracts" else f"${pm.get('volume', 0):,.0f}"
    print(f"  {pm['title']}  {pm['url']}  volume {vol}")
    for t, p in (pm.get("prob") or {}).items():
        mv = (pm.get("move") or {}).get(t)
        print(f"  {t}: {p:.0%}" + (f" (moved {mv * 100:+.1f} pts)" if mv is not None else ""))
    for t, f in (pm.get("flow") or {}).items():
        print(f"  {t}: {f['money_pct']:.0f}% of money (${f['usd']:,.0f}), {f['ticket_pct']:.0f}% of trades ({f['trades']:,})")
    if pm.get("flow_complete") is False:
        print("  (newest trades only: too many to page through)")
    for b in pm.get("big_trades", [])[:10]:
        tag = f"[{b['label']}] " if b["label"] else ""
        print(f"  • {tag}${b['usd']:,.0f} on {b['team']} by {b['trader']}  {b['source_url']}")
    if not pm.get("whales"):
        print(f"  No whale or big bets ($1M+) on {name}.")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("game", nargs="?")
    ap.add_argument("--backtest", action="store_true", help="past game: build the pick as of kickoff, lock it, grade it")
    ap.add_argument("--lock", action="store_true", help="upcoming game: lock the pick now")
    ap.add_argument("--patterns", action="store_true", help="run the Claude pattern agent")
    ap.add_argument("--money", action="store_true", help="run the Claude money-signal agent (upcoming games)")
    ap.add_argument("--markets", "--polymarket", dest="markets", action="store_true",
                    help="pull Polymarket and Kalshi prices, money flow and big trades (free)")
    ap.add_argument("--odds", action="store_true", help="take a live odds snapshot first (uses The Odds API credits)")
    ap.add_argument("--explore", metavar="SUBJECT", help="run the number explorer instead")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    init_db()
    with Session(engine) as s:
        if args.explore:
            from app.agent.research import find_patterns

            payload = find_patterns(args.explore, sport="NFL", max_claims=8)
            jobs.store_analysis(s, "explorer", f"{args.explore.lower()}|nfl", payload)
            print(f"Number explorer: {args.explore}")
            print_claims(payload)
            return

        if not args.game:
            ap.error("give a game id, or --explore")
        nfl.sync_games(s, nfl.current_season(date.today()))
        game = find_game(s, args.game)
        print(f"{game.id}: {game.away} @ {game.home}, kickoff {game.kickoff:%Y-%m-%d %H:%M} UTC"
              + (f", final {game.away_score}-{game.home_score}" if game.is_final else ""))

        if args.markets:
            cutoff = None
            if args.backtest:
                from datetime import timedelta
                cutoff = game.kickoff - timedelta(minutes=settings.lock_minutes_before)
            snaps = jobs.refresh_markets(s, game, cutoff=cutoff)
            print_market("Polymarket", snaps["polymarket"])
            print_market("Kalshi", snaps["kalshi"])
        if args.odds:
            print("odds snapshot:", jobs.snapshot_odds(s))
        if args.money:
            if args.backtest:
                print("(--money is skipped for backtests: today's pages could leak the result)")
            else:
                row = jobs.run_money(s, game)
                p = row.payload
                print("Money signals:")
                for sp in p["splits"]:
                    print(f"  • {sp['team']} {sp['market']}: {sp['ticket_pct']}% tickets / {sp['money_pct']}% money  "
                          f"[{sp['status']}] {sp['source_url']}")
                real = [b for b in p["bets"] if b["label"] in ("whale bet", "big bet")]
                for b in real:
                    print(f"  • {b['label']}: ${b['amount_usd']:,.0f} on {b['team']} [{b['status']}] {b['source_url']}")
                if not p["splits"]:
                    print("  • No public splits found.")
                if not real:
                    print("  • No whale or big bets reported.")
                if p.get("error"):
                    print(f"  ! {p['error']}")

        if args.backtest:
            pick = picks.lock_pick(s, game, backtest=True)
            picks.grade_picks(s)
            s.refresh(pick)
        elif args.lock:
            pick = picks.lock_pick(s, game)
        else:
            pick = picks.upsert_pick(s, game)
        d = pick.detail
        r = d["result"]
        print(f"\nDate number: {d['date_number']['explain']} ({d['date_number']['meaning']})")
        for team, m in d["matchup"].items():
            players = ", ".join(f"{p['name']} No.{p['jersey']}" for p in m["key_players"])
            print(f"  {team}: {m['record']} ({m['record_number']}), streak {m['streak']}; {players}")
        print(f"\nPICK: {pick.winner}" + ("  [LOW CONFIDENCE]" if pick.low_confidence else "")
              + ("  [tiebreak: favorite]" if pick.tiebreak else "")
              + (f"  locked {pick.locked_at:%Y-%m-%d %H:%M} UTC" if pick.locked else "  (draft)")
              + ("  [backtest]" if pick.backtest else ""))
        for team, sc in r["scores"].items():
            print(f"  {team}: numerology {sc['numerology']}  money {sc['money']}  strength {sc['strength']}  = {sc['total']}")
        for x in r["reasons"]:
            print(f"  - {x}")
        if pick.result:
            print(f"RESULT: {pick.result}   (favorite {pick.favorite}: {pick.favorite_result})")
        print(DISCLAIMER)

        if args.patterns:
            if not settings.has_claude:
                raise SystemExit("ANTHROPIC_API_KEY is not set")
            row = jobs.run_patterns(s, game)
            print("\nPatterns:")
            print_claims(row.payload)
        if args.json:
            print(json.dumps(d, indent=2, default=str))


if __name__ == "__main__":
    main()
