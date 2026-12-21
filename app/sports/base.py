"""Sport registry. Each sport plugs in an adapter; only NFL is live so far."""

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
    Sport("nba", "NBA", "basketball_nba", False),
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
