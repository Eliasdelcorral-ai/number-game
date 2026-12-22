"""Live market data for games people are looking at.

Each game keeps a small in-memory cache per market (see markets.TradeBook), so a refresh only
asks Polymarket and Kalshi for trades newer than the last one it saw. The first refresh of a busy
game can take a few minutes (Kalshi rate-limits paging); after that a refresh takes a second or two.

Before kickoff, a fresh snapshot is saved and the draft pick re-scored at most every
STORE_SECONDS. After kickoff the live feed is display-only: the locked pick never changes.
"""

from __future__ import annotations

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from sqlmodel import Session

from .db import Game, engine, utcnow
from .sources import kalshi, markets, polymarket

log = logging.getLogger(__name__)

LIVE_SECONDS = 15  # minimum time between refreshes of one game
STORE_SECONDS = 300  # save a snapshot and re-score the draft pick at most this often
LIVE_HOURS_AFTER_KICKOFF = 5  # keep the live feed going through the game


class _GameLive:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.caches: dict[str, dict] = {"polymarket": {}, "kalshi": {}}
        self.snaps: dict[str, dict] = {}
        self.refreshed = 0.0
        self.stored = 0.0
        self.running = False
        self.last_seen = time.time()


_GAMES: dict[str, _GameLive] = {}
_GAMES_LOCK = threading.Lock()


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def is_live(game: Game, now: Optional[datetime] = None) -> bool:
    """Live while the markets trade: up to 8 days before kickoff and through the game."""
    now = now or utcnow()
    k = _aware(game.kickoff)
    return not game.is_final and now - timedelta(hours=LIVE_HOURS_AFTER_KICKOFF) < k < now + timedelta(days=8)


def _entry(game_id: str) -> _GameLive:
    with _GAMES_LOCK:
        e = _GAMES.get(game_id)
        if e is None:
            e = _GAMES[game_id] = _GameLive()
        e.last_seen = time.time()
        return e


def _forget_stale() -> None:
    cutoff = time.time() - 6 * 3600
    with _GAMES_LOCK:
        for gid in [g for g, e in _GAMES.items() if e.last_seen < cutoff and not e.running]:
            del _GAMES[gid]


def refresh(game: Game, *, store: Optional[bool] = None) -> dict[str, dict]:
    """Refresh both markets for a game now (blocking) and return their snapshots.
    store: save snapshots and re-score the draft pick (default: before kickoff, every STORE_SECONDS)."""
    e = _entry(game.id)
    with e.lock:
        e.running = True
        try:
            args = (game.away, game.home, game.local_date, _aware(game.kickoff))
            snaps = {}
            for name, mod in (("polymarket", polymarket), ("kalshi", kalshi)):
                try:
                    snaps[name] = mod.game_snapshot(*args, cache=e.caches[name], sport=game.sport)
                except Exception as exc:  # noqa: BLE001 - one market failing shouldn't hide the other
                    log.exception("live %s refresh failed for %s", name, game.id)
                    snaps[name] = {"found": False, "error": str(exc), "source": name.capitalize()}
            e.snaps = snaps
            e.refreshed = time.time()
            before_kickoff = _aware(game.kickoff) > utcnow()
            if store is None:
                store = before_kickoff and time.time() - e.stored >= STORE_SECONDS
            if store and before_kickoff:
                _store(game.id, snaps)
                e.stored = time.time()
            return snaps
        finally:
            e.running = False


def _store(game_id: str, snaps: dict[str, dict]) -> None:
    from .jobs import store_analysis
    from .picks import PickClosed, upsert_pick

    with Session(engine) as s:
        for name, payload in snaps.items():
            if not payload.get("error"):
                store_analysis(s, name, game_id, payload)
        g = s.get(Game, game_id)
        if g is not None:
            try:
                upsert_pick(s, g)
            except PickClosed:
                pass


def snapshot(game: Game) -> dict[str, Any]:
    """The latest live data for a game, starting a background refresh if it's due.
    Never blocks on the network."""
    e = _entry(game.id)
    due = time.time() - e.refreshed >= LIVE_SECONDS
    if due and not e.running and is_live(game):
        e.running = True  # claim it before the thread starts, so only one refresh runs
        g = Game.model_validate(game.model_dump())

        def work() -> None:
            try:
                refresh(g)
            except Exception:  # noqa: BLE001
                log.exception("live refresh failed for %s", g.id)
            finally:
                e.running = False
                _forget_stale()

        threading.Thread(target=work, daemon=True, name=f"live-{game.id}").start()
    snaps = e.snaps
    return {
        "ready": bool(snaps),
        "refreshing": e.running or (due and is_live(game)),
        "updated": datetime.fromtimestamp(e.refreshed, timezone.utc) if e.refreshed else None,
        "polymarket": snaps.get("polymarket"),
        "kalshi": snaps.get("kalshi"),
        "markets": markets.combine({"Polymarket": snaps.get("polymarket"), "Kalshi": snaps.get("kalshi")}, game.away, game.home)
        if snaps
        else None,
    }
