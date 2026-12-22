"""The Odds API client (https://the-odds-api.com). Odds and our own snapshot history for line movement.

The free tier is 500 credits/month. One call for NFL with markets h2h,spreads,totals in the US
region costs 3 credits, so the scheduler only refreshes every few hours.
"""

from __future__ import annotations

import logging
import statistics
from datetime import datetime, timedelta
from typing import Optional

import httpx
from sqlmodel import Session, select

from ..config import settings
from ..db import Game, OddsSnapshot
from ..sports.base import SPORTS_BY_KEY
from ..sports.nfl_teams import NAME_TO_CODE

log = logging.getLogger(__name__)

BASE = "https://api.the-odds-api.com/v4"


class OddsAPIError(RuntimeError):
    pass


def american_to_prob(odds: int) -> float:
    return 100 / (odds + 100) if odds > 0 else -odds / (-odds + 100)


def prob_to_american(p: float) -> int:
    p = min(max(p, 0.001), 0.999)
    return round(-100 * p / (1 - p)) if p >= 0.5 else round(100 * (1 - p) / p)


def devig(away_ml: int, home_ml: int) -> tuple[float, float]:
    """Implied win probabilities with the bookmaker margin removed."""
    a, h = american_to_prob(away_ml), american_to_prob(home_ml)
    return a / (a + h), h / (a + h)


def fetch_odds(sport_key: str = "nfl") -> tuple[list[dict], Optional[str]]:
    if not settings.has_odds:
        raise OddsAPIError("ODDS_API_KEY is not set")
    sport = SPORTS_BY_KEY[sport_key]
    resp = httpx.get(
        f"{BASE}/sports/{sport.odds_key}/odds/",
        params={
            "apiKey": settings.odds_api_key,
            "regions": "us",
            "markets": "h2h,spreads,totals",
            "oddsFormat": "american",
        },
        timeout=30,
    )
    if resp.status_code != 200:
        raise OddsAPIError(f"The Odds API returned {resp.status_code}: {resp.text[:200]}")
    return resp.json(), resp.headers.get("x-requests-remaining")


def _consensus(event: dict) -> dict:
    """Median prices across bookmakers."""
    home, away = event["home_team"], event["away_team"]
    probs_home, probs_away, spreads, totals = [], [], [], []
    books = 0
    for bm in event.get("bookmakers", []):
        books += 1
        for m in bm.get("markets", []):
            outs = {o["name"]: o for o in m.get("outcomes", [])}
            if m["key"] == "h2h" and home in outs and away in outs:
                probs_home.append(american_to_prob(outs[home]["price"]))
                probs_away.append(american_to_prob(outs[away]["price"]))
            elif m["key"] == "spreads" and home in outs and "point" in outs[home]:
                spreads.append(outs[home]["point"])
            elif m["key"] == "totals" and "Over" in outs and "point" in outs["Over"]:
                totals.append(outs["Over"]["point"])
    return {
        "home_ml": prob_to_american(statistics.median(probs_home)) if probs_home else None,
        "away_ml": prob_to_american(statistics.median(probs_away)) if probs_away else None,
        "home_spread": statistics.median(spreads) if spreads else None,
        "total": statistics.median(totals) if totals else None,
        "books": books,
    }


def match_game(session: Session, event: dict) -> Optional[Game]:
    home = NAME_TO_CODE.get(event["home_team"])
    away = NAME_TO_CODE.get(event["away_team"])
    if not home or not away:
        return None
    ko = datetime.fromisoformat(event["commence_time"].replace("Z", "+00:00"))
    for g in session.exec(select(Game).where(Game.home == home, Game.away == away)):
        if abs(g.kickoff - ko) < timedelta(hours=36):
            return g
    return None


def snapshot_odds(session: Session, sport_key: str = "nfl") -> dict:
    """Pull current odds and store one snapshot per matched game."""
    events, remaining = fetch_odds(sport_key)
    stored = 0
    for ev in events:
        game = match_game(session, ev)
        if not game:
            continue
        c = _consensus(ev)
        if c["home_ml"] is None and c["home_spread"] is None:
            continue
        session.add(OddsSnapshot(game_id=game.id, source="odds_api", **c))
        stored += 1
    session.commit()
    log.info("odds snapshot: %d games, %s credits left", stored, remaining)
    return {"games": stored, "credits_remaining": remaining}


def snapshots(session: Session, game_id: str) -> list[OddsSnapshot]:
    return list(
        session.exec(select(OddsSnapshot).where(OddsSnapshot.game_id == game_id).order_by(OddsSnapshot.taken_at))
    )


def line_view(session: Session, game: Game, as_of: Optional[datetime] = None) -> dict:
    """Opening vs current line. Live Odds API snapshots win over the schedule feed's line."""
    snaps = [s for s in snapshots(session, game.id) if as_of is None or s.taken_at <= as_of]
    live = [s for s in snaps if s.source == "odds_api" and s.home_ml is not None]
    use = live or [s for s in snaps if s.home_ml is not None]
    if not use and game.home_ml is not None and game.away_ml is not None:
        # No snapshot stored yet: fall back to the schedule feed's line.
        spread = -game.spread_line if game.spread_line is not None else None
        use = [OddsSnapshot(game_id=game.id, source="schedule", away_ml=game.away_ml, home_ml=game.home_ml, home_spread=spread)]
    if not use:
        return {"available": False}
    first, last = use[0], use[-1]
    p_away, p_home = devig(last.away_ml, last.home_ml)
    o_away, o_home = devig(first.away_ml, first.home_ml)
    favorite = game.home if p_home > p_away else game.away if p_away > p_home else None
    return {
        "available": True,
        "source": last.source,
        "source_label": "The Odds API (median of US books)" if last.source == "odds_api" else ("nflverse schedule feed" if game.sport == "nfl" else "ESPN (DraftKings line)"),
        "snapshots": len(use),
        "opening": first,
        "current": last,
        "prob": {game.away: p_away, game.home: p_home},
        "open_prob": {game.away: o_away, game.home: o_home},
        "move": {game.away: p_away - o_away, game.home: p_home - o_home},
        "favorite": favorite,
        "taken_at": last.taken_at,
    }
