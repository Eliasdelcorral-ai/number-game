"""Sport registry. Each sport plugs in an adapter; NFL and NBA are live so far."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Sport:
    key: str
    name: str
    odds_key: str  # The Odds API sport key
    enabled: bool


SPORTS: list[Sport] = [
    Sport("nfl", "NFL", "americanfootball_nfl", True),
    Sport("nba", "NBA", "basketball_nba", True),
    Sport("mlb", "MLB", "baseball_mlb", False),
    Sport("nhl", "NHL", "icehockey_nhl", False),
    Sport("soccer", "Soccer", "soccer_epl", False),
    Sport("ncaaf", "College Football", "americanfootball_ncaaf", False),
    Sport("ncaab", "College Basketball", "basketball_ncaab", False),
    Sport("ufc", "UFC", "mma_mixed_martial_arts", False),
    Sport("golf", "Golf", "golf_pga_championship_winner", False),
    Sport("tennis", "Tennis", "tennis_atp_aus_open_singles", False),
    Sport("nascar", "NASCAR", "motorsport_nascar", False),
]

SPORTS_BY_KEY = {s.key: s for s in SPORTS}


def adapter(sport: str):
    """The data module for a sport: sync_games, team_context, injury_load, current_season, SOURCE_PAGES."""
    if sport == "nba":
        from . import nba

        return nba
    from . import nfl

    return nfl


def teams(sport: str) -> dict[str, str]:
    """Team code -> full name for a sport."""
    if sport == "nba":
        from .nba_teams import TEAMS
    else:
        from .nfl_teams import TEAMS
    return TEAMS


def team_name(code: str, sport: str = "nfl") -> str:
    return teams(sport).get(code, code)


def nickname(code: str, sport: str = "nfl") -> str:
    if sport == "nba":
        from .nba_teams import nickname as nba_nick

        return nba_nick(code)
    return team_name(code, sport).split()[-1]


def enabled_sports() -> list[str]:
    return [s.key for s in SPORTS if s.enabled]
