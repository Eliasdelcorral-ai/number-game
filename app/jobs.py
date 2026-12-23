"""Background jobs: schedule sync, odds snapshots, pick locking, grading. Also callable by hand:

    python -m app.jobs sync | odds | markets | lock | grade
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import datetime, timedelta, timezone
from typing import Optional

from sqlmodel import Session, select

from .agent.research import find_money, find_patterns
from .config import settings
from .db import Analysis, Game, engine, init_db, latest_analysis, utcnow
from .numerology import date_number
from .picks import PickClosed, due_for_lock, grade_picks, lock_pick
from .sources import kalshi, odds_api, polymarket
from .sports import nfl
from .sports.base import SPORTS_BY_KEY, adapter, enabled_sports, team_name

log = logging.getLogger(__name__)


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def sync_schedule(session: Session, *, quick: bool = False) -> int:
    """Games and scores for every enabled sport. One sport failing doesn't stop the others.
    quick=True (app startup) skips Elo and draft re-scoring; the scheduler's first run does them."""
    n = 0
    for sport in enabled_sports():
        mod = adapter(sport)
        try:
            n += mod.sync_games(session, mod.current_season())
        except Exception:
            log.exception("%s schedule sync failed", sport)
            session.rollback()
    now = utcnow()
    for g in session.exec(select(Game).where(Game.sport == "nfl", Game.kickoff > now, Game.kickoff < now + timedelta(days=14))):
        nfl.record_schedule_snapshot(session, g)
    if not quick:
        refresh_elo(session)
        rescore_drafts(session)
    return n


SNAPSHOT_KEEP_HOURS = 48
PRUNED_KINDS = ("polymarket", "kalshi")


def prune_snapshots(session: Session) -> int:
    """Market snapshots pile up hourly (more while someone watches a game). Keep the last 48 hours
    and the newest copy for every game; locked picks carry their own copy in their detail."""
    from sqlmodel import delete

    cutoff = utcnow() - timedelta(hours=SNAPSHOT_KEEP_HOURS)
    rows = session.exec(
        select(Analysis.id, Analysis.kind, Analysis.key, Analysis.created_at).where(Analysis.kind.in_(PRUNED_KINDS))
    ).all()
    newest: dict[tuple[str, str], tuple] = {}
    for r in rows:
        k = (r.kind, r.key)
        if k not in newest or r.created_at > newest[k].created_at:
            newest[k] = r
    keep = {r.id for r in newest.values()}
    doomed = [r.id for r in rows if r.id not in keep and r.created_at < cutoff]
    for i in range(0, len(doomed), 500):
        session.exec(delete(Analysis).where(Analysis.id.in_(doomed[i : i + 500])))
    session.commit()
    if doomed:
        log.info("pruned %d old market snapshots", len(doomed))
    return len(doomed)


def refresh_elo(session: Session) -> None:
    """Store a pre-game Elo win chance for every game of the season (see app/ratings.py)."""
    from . import ratings

    for sport in enabled_sports():
        try:
            table = ratings.build_table(session, sport)
        except Exception:
            log.exception("%s Elo table failed", sport)
            continue
        row = latest_analysis(session, "elo", sport) or Analysis(kind="elo", key=sport, payload_json="{}")
        row.payload_json, row.created_at = json.dumps(table), utcnow()  # one row per sport, replaced each hour
        session.add(row)
        session.commit()


DRAFT_DAYS_AHEAD = {"nfl": 8, "nba": 2}  # the games the Today page shows


def rescore_drafts(session: Session) -> int:
    """Re-score the draft picks the Today page shows, so it can show them without waiting."""
    from .picks import upsert_pick

    now = utcnow()
    n = 0
    for g in session.exec(select(Game).where(Game.kickoff > now, Game.kickoff < now + timedelta(days=8))).all():
        if _aware(g.kickoff) > now + timedelta(days=DRAFT_DAYS_AHEAD.get(g.sport, 8)):
            continue
        try:
            upsert_pick(session, g)
            n += 1
        except PickClosed:
            pass
        except Exception:
            log.exception("could not re-score %s", g.id)
            session.rollback()
    return n


def rescore_drafts_now() -> None:
    with Session(engine) as s:
        rescore_drafts(s)


def snapshot_odds(session: Session) -> Optional[dict]:
    if not settings.has_odds:
        log.info("no ODDS_API_KEY; skipping odds snapshot")
        return None
    return odds_api.snapshot_odds(session, "nfl")


def refresh_polymarket(session: Session, game: Game, *, cutoff: Optional[datetime] = None, max_pages: Optional[int] = None) -> Analysis:
    payload = polymarket.game_snapshot(game.away, game.home, game.local_date, _aware(game.kickoff), cutoff=cutoff, sport=game.sport, max_pages=max_pages)
    return store_analysis(session, "polymarket", game.id, payload)


def refresh_kalshi(session: Session, game: Game, *, cutoff: Optional[datetime] = None, max_pages: Optional[int] = None) -> Analysis:
    payload = kalshi.game_snapshot(game.away, game.home, game.local_date, _aware(game.kickoff), cutoff=cutoff, sport=game.sport, max_pages=max_pages)
    return store_analysis(session, "kalshi", game.id, payload)


def refresh_markets(
    session: Session, game: Game, *, cutoff: Optional[datetime] = None, max_pages: Optional[int] = None
) -> dict[str, dict]:
    """Polymarket and Kalshi for one game. A failure on one doesn't stop the other."""
    out = {}
    for name, fn in (("polymarket", refresh_polymarket), ("kalshi", refresh_kalshi)):
        try:
            out[name] = fn(session, game, cutoff=cutoff, max_pages=max_pages).payload
        except Exception as exc:  # noqa: BLE001 - keep the other market going
            log.exception("%s refresh failed for %s", name, game.id)
            out[name] = {"found": False, "error": str(exc)}
    return out


MARKET_DAYS_AHEAD = {"nfl": 8, "nba": 2}  # NBA: up to 15 games a day, so only the next two days


def refresh_polymarket_upcoming(session: Session) -> int:
    """Hourly: refresh Polymarket and Kalshi for games in the next 8 days, save the snapshots and
    re-score their draft picks. Uses the live caches, so only new trades are fetched."""
    from . import live

    now = utcnow()
    n = 0
    for g in session.exec(select(Game).where(Game.kickoff > now, Game.kickoff < now + timedelta(days=8))).all():
        if _aware(g.kickoff) > now + timedelta(days=MARKET_DAYS_AHEAD.get(g.sport, 8)):
            continue
        snaps = live.refresh(g, store=True)
        if all(p.get("error") for p in snaps.values()):
            log.warning("markets %s: %s", g.id, "; ".join(p["error"] for p in snaps.values()))
            continue
        n += 1
    return n


def store_analysis(session: Session, kind: str, key: str, payload: dict) -> Analysis:
    row = Analysis(kind=kind, key=key, model=payload.get("model", ""), payload_json=json.dumps(payload, default=str))
    session.add(row)
    session.commit()
    session.refresh(row)
    return row


def run_money(session: Session, game: Game) -> Analysis:
    payload = find_money(
        away=game.away,
        home=game.home,
        away_name=team_name(game.away, game.sport),
        home_name=team_name(game.home, game.sport),
        kickoff=_aware(game.kickoff),
    )
    return store_analysis(session, "money", game.id, payload)


def game_context_text(game: Game) -> str:
    dn = date_number(datetime.fromisoformat(game.local_date).date())
    parts = [
        f"Game: {team_name(game.away, game.sport)} at {team_name(game.home, game.sport)}, {game.local_date} "
        f"({SPORTS_BY_KEY[game.sport].name}{f', week {game.week}' if game.week else ''}, {game.season} season)"
        + (f", {game.stadium}" if game.stadium else ""),
        f"Date number: {dn.value} ({dn.explain()})",
    ]
    for side in ("away", "home"):
        ctx = adapter(game.sport).team_context(game, side)
        players = ", ".join(f"{p.name} ({p.position}, No. {p.jersey})" for p in ctx.key_players if p.jersey is not None)
        parts.append(f"{team_name(ctx.team, game.sport)}: record {ctx.record}, streak {ctx.streak_text}; key players: {players or 'n/a'}")
    parts.append(
        "Find patterns that tie these numbers (date number, jersey numbers, records, this matchup's history, "
        "scores between these teams) to real, checkable facts."
    )
    return "\n".join(parts)


def run_patterns(session: Session, game: Game, *, cutoff: Optional[datetime] = None) -> Analysis:
    payload = find_patterns(
        f"{team_name(game.away, game.sport)} at {team_name(game.home, game.sport)}, {game.local_date}",
        sport=SPORTS_BY_KEY[game.sport].name,
        context=game_context_text(game),
        cutoff=cutoff or _aware(game.kickoff),
        max_claims=6,
    )
    return store_analysis(session, "patterns", game.id, payload)


def lock_due(session: Session) -> int:
    n = 0
    for game in due_for_lock(session):
        if settings.auto_money_agent and settings.has_claude:
            existing = latest_analysis(session, "money", game.id)
            if not existing or _aware(existing.created_at) < utcnow() - timedelta(hours=6):
                try:
                    run_money(session, game)
                except Exception:  # never let research failure block a lock
                    log.exception("money research failed for %s", game.id)
        try:
            from . import live

            live.refresh(game, store=True)  # incremental: the hourly job already holds older trades
        except Exception:
            log.exception("market refresh failed before lock")
        if settings.has_odds:
            try:
                snapshot_odds(session)
            except Exception:
                log.exception("odds snapshot failed before lock")
        try:
            lock_pick(session, game)
            n += 1
        except PickClosed:
            pass
    return n


def grade(session: Session) -> int:
    sync_schedule(session)
    return grade_picks(session)


def _with_session(fn):
    def run():
        try:
            with Session(engine) as s:
                fn(s)
        except Exception:
            log.exception("job %s failed", fn.__name__)

    run.__name__ = fn.__name__
    return run


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler

    sched = BackgroundScheduler(timezone="UTC")
    now = datetime.now(timezone.utc)
    sched.add_job(_with_session(sync_schedule), "interval", hours=1, next_run_time=now)
    sched.add_job(_with_session(snapshot_odds), "interval", hours=settings.odds_refresh_hours, next_run_time=now + timedelta(seconds=30))
    sched.add_job(_with_session(refresh_polymarket_upcoming), "interval", hours=1, next_run_time=now + timedelta(seconds=45))
    sched.add_job(_with_session(lock_due), "interval", minutes=5, next_run_time=now + timedelta(minutes=1))
    sched.add_job(_with_session(grade), "interval", hours=1, next_run_time=now + timedelta(minutes=2))
    sched.add_job(_with_session(prune_snapshots), "interval", hours=6, next_run_time=now + timedelta(minutes=10))
    sched.start()
    return sched


def main(argv: list[str]) -> None:
    logging.basicConfig(level=logging.INFO)
    init_db()
    jobs = {"sync": sync_schedule, "odds": snapshot_odds, "polymarket": refresh_polymarket_upcoming, "markets": refresh_polymarket_upcoming, "lock": lock_due, "grade": grade, "prune": prune_snapshots}
    if len(argv) != 1 or argv[0] not in jobs:
        print(f"usage: python -m app.jobs {{{'|'.join(jobs)}}}")
        sys.exit(2)
    with Session(engine) as s:
        print(jobs[argv[0]](s))


if __name__ == "__main__":
    main(sys.argv[1:])
