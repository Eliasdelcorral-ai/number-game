"""Elo team ratings.

Every team starts at 1500. After each game the winner takes points from the loser: more for an
upset, more for a bigger margin. Each new season, ratings move part of the way back to 1500.
The settings below were tuned on early seasons only (scripts/tune_strength.py), then checked on
later ones.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, timezone
from typing import Iterable, Optional

from .history import HGame


@dataclass(frozen=True)
class EloSettings:
    k: float
    home: float  # rating points added to the home team
    carry: float  # share of a team's distance from 1500 kept into the next season
    rest_pts: float = 0.0  # rating points per day of rest advantage (capped at 3 days)
    b2b_pts: float = 0.0  # rating points taken off a team on the second night of a back-to-back


# Tuned by scripts/tune_strength.py (NFL 2006-2017, NBA 2024-2025); see reports/strength_tuning.md.
SETTINGS = {
    "nfl": EloSettings(k=20, home=48, carry=0.5, rest_pts=10),
    "nba": EloSettings(k=10, home=35, carry=0.4, rest_pts=10, b2b_pts=60),
}


def expected(diff: float) -> float:
    """Win chance for a team rated `diff` points above its opponent."""
    return 1 / (1 + 10 ** (-diff / 400))


def mov_mult(margin: int, diff_winner: float) -> float:
    """Margin-of-victory multiplier; damped when the favorite wins big, so ratings don't run away."""
    return math.log(abs(margin) + 1) * 2.2 / (diff_winner * 0.001 + 2.2)


class Elo:
    def __init__(self, s: EloSettings):
        self.s = s
        self.r: dict[str, float] = {}
        self.season: dict[str, int] = {}

    def rating(self, team: str, season: int) -> float:
        r = self.r.get(team, 1500.0)
        last = self.season.get(team)
        if last is not None and last != season:
            r = 1500 + (r - 1500) * self.s.carry ** (season - last)
            self.r[team], self.season[team] = r, season
        return r

    def diff(self, g: HGame) -> float:
        """Away rating minus home rating, with home edge and schedule spots."""
        d = self.rating(g.away, g.season) - self.rating(g.home, g.season)
        if not g.neutral:
            d -= self.s.home
        d += spot_points(g, self.s)
        return d

    def prob(self, g: HGame) -> float:
        """Away team's win chance before the game."""
        return expected(self.diff(g))

    def update(self, g: HGame) -> None:
        d = self.diff(g)
        p = expected(d)
        if g.away_score == g.home_score:
            result, margin, dw = 0.5, 0, 0.0
        else:
            away_won = g.away_score > g.home_score
            result = 1.0 if away_won else 0.0
            margin = g.away_score - g.home_score
            dw = d if away_won else -d
        mult = mov_mult(margin, dw) if margin else 1.0
        delta = self.s.k * mult * (result - p)
        self.r[g.away] = self.rating(g.away, g.season) + delta
        self.r[g.home] = self.rating(g.home, g.season) - delta
        self.season[g.away] = self.season[g.home] = g.season

    def run(self, games: Iterable[HGame]) -> list[tuple[HGame, float]]:
        """Walk through games in order; returns each game with the away win chance before it."""
        out = []
        for g in games:
            out.append((g, self.prob(g)))
            self.update(g)
        return out


def spot_points(g: HGame, s: EloSettings) -> float:
    """Schedule-spot edge for the away team, in rating points."""
    pts = 0.0
    if s.rest_pts and g.away_rest is not None and g.home_rest is not None:
        pts += s.rest_pts * max(-3, min(3, g.away_rest - g.home_rest))
    if s.b2b_pts:
        if g.away_rest == 1:
            pts -= s.b2b_pts
        if g.home_rest == 1:
            pts += s.b2b_pts
    return pts


def spots(g: HGame) -> list[str]:
    """Plain-language schedule spots for a game."""
    out = []
    for team, rest, other in ((g.away, g.away_rest, g.home_rest), (g.home, g.home_rest, g.away_rest)):
        if rest is None:
            continue
        if g.sport == "nba" and rest == 1:
            out.append(f"{team} played last night (back-to-back)")
        elif g.sport == "nfl" and rest >= 13:
            out.append(f"{team} is coming off a bye ({rest} days of rest)")
        elif g.sport == "nfl" and rest <= 4:
            out.append(f"{team} is on a short week ({rest} days of rest)")
        if other is not None and g.sport == "nba" and rest - other >= 2:
            out.append(f"{team} has {rest - other} more days of rest")
    return out


def log_loss(pairs: Iterable[tuple[float, Optional[bool]]]) -> float:
    total, n = 0.0, 0
    for p, won in pairs:
        if won is None:
            continue
        p = min(max(p, 1e-6), 1 - 1e-6)
        total -= math.log(p if won else 1 - p)
        n += 1
    return total / n if n else float("nan")


# ---------------------------------------------------------------------------
# Live table: a pre-game Elo win chance for every game of the current season
# ---------------------------------------------------------------------------


def build_table(session, sport: str) -> dict[str, dict]:
    """game id -> {"p": away win chance, "away"/"home": ratings, "spots": [...]}, each from games
    finished before it only. Past seasons come from app.history; this season from the database."""
    from sqlmodel import select

    from . import history
    from .db import Game
    from .sports.base import adapter

    season = adapter(sport).current_season()
    rows = session.exec(select(Game).where(Game.sport == sport, Game.season == season)).all()
    if sport == "nfl":
        past = history.nfl_games(2002, season - 1)
        info = {r["game_id"]: r for r in history.nfl_schedule_rows(season)}
    else:
        past = history.nba_games(tuple(range(season - 3, season)))
        info = {}

    def rest(v):
        return int(float(v)) if v not in (None, "", "NA") else None

    current = []
    for g in rows:
        r = info.get(g.id, {})
        current.append(history.HGame(
            sport=sport, season=season, game_id=g.id, day=date.fromisoformat(g.local_date),
            kickoff=g.kickoff if g.kickoff.tzinfo else g.kickoff.replace(tzinfo=timezone.utc),
            away=g.away, home=g.home,
            away_score=g.away_score if g.is_final else -1, home_score=g.home_score if g.is_final else -1,
            neutral=r.get("location") == "Neutral", playoff=g.game_type not in ("REG", None, ""),
            away_rest=rest(r.get("away_rest")), home_rest=rest(r.get("home_rest")),
        ))
    current.sort(key=lambda g: g.kickoff)
    if sport == "nba":
        history._add_nba_rest(current)
    elo = Elo(SETTINGS[sport])
    for g in past:
        elo.update(g)
    table = {}
    for g in current:
        table[g.game_id] = {
            "p": round(elo.prob(g), 4),
            "away": round(elo.rating(g.away, season)),
            "home": round(elo.rating(g.home, season)),
            "spots": spots(g),
        }
        if g.away_score >= 0:
            elo.update(g)
    return table
