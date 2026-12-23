"""Past seasons as plain rows, for tuning and testing rules on games the app never saw.

NFL: nflverse games.csv (2006 on: results, closing moneylines, rest days, starting QBs) plus each
season's roster (QB jersey and birth date). NBA: ESPN team schedules (results only; ESPN's past
scoreboards carry no odds). Both are cached on disk.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional

from .config import settings

# Relocated NFL franchises keep one code, so ratings carry over.
NFL_FRANCHISE = {"OAK": "LV", "SD": "LAC", "STL": "LA"}


@dataclass
class HGame:
    sport: str
    season: int
    game_id: str
    day: date
    kickoff: datetime  # UTC
    away: str
    home: str
    away_score: int
    home_score: int
    neutral: bool = False
    playoff: bool = False
    away_prob: Optional[float] = None  # de-vigged closing moneyline, when known
    away_rest: Optional[int] = None
    home_rest: Optional[int] = None
    weekday: str = ""
    gametime: str = ""  # local kickoff time, HH:MM (NFL: Eastern)
    qb: dict = field(default_factory=dict)  # team -> {"name", "jersey", "birth"}

    @property
    def winner(self) -> Optional[str]:
        if self.away_score == self.home_score:
            return None
        return self.away if self.away_score > self.home_score else self.home

    @property
    def favorite(self) -> Optional[str]:
        if self.away_prob is None or self.away_prob == 0.5:
            return None
        return self.away if self.away_prob > 0.5 else self.home


def american_to_prob(ml: float) -> float:
    return 100 / (ml + 100) if ml > 0 else -ml / (-ml + 100)


def devig(away_ml: Optional[float], home_ml: Optional[float]) -> Optional[float]:
    if not away_ml or not home_ml:
        return None
    a, h = american_to_prob(away_ml), american_to_prob(home_ml)
    return a / (a + h)


def _num(v: str) -> Optional[float]:
    try:
        return float(v) if v not in ("", "NA", None) else None
    except ValueError:
        return None


def nfl_schedule_rows(season: int) -> list[dict]:
    from .sports import nfl

    return [r for r in nfl.load_csv("schedule") if r["season"] == str(season)]


def nfl_games(first: int = 2006, last: int = 2100, *, with_qbs: bool = False) -> list[HGame]:
    from .sports import nfl

    out = []
    rosters: dict[int, dict[str, dict]] = {}
    for r in nfl.load_csv("schedule"):
        season = int(r["season"])
        if not (first <= season <= last) or r["result"] in ("", "NA"):
            continue
        away = NFL_FRANCHISE.get(r["away_team"], r["away_team"])
        home = NFL_FRANCHISE.get(r["home_team"], r["home_team"])
        g = HGame(
            sport="nfl", season=season, game_id=r["game_id"], day=date.fromisoformat(r["gameday"]),
            kickoff=nfl.kickoff_utc(r["gameday"], r["gametime"]), away=away, home=home,
            away_score=int(r["away_score"]), home_score=int(r["home_score"]),
            neutral=r.get("location") == "Neutral", playoff=r["game_type"] != "REG",
            away_prob=devig(_num(r["away_moneyline"]), _num(r["home_moneyline"])),
            away_rest=int(_num(r["away_rest"]) or 7), home_rest=int(_num(r["home_rest"]) or 7),
            weekday=r["weekday"], gametime=r["gametime"],
        )
        if with_qbs:
            if season not in rosters:
                try:
                    rosters[season] = {x["gsis_id"]: x for x in nfl.load_csv("roster", season) if x.get("gsis_id")}
                except RuntimeError:
                    rosters[season] = {}
            for team, qid, qname in ((away, r["away_qb_id"], r["away_qb_name"]), (home, r["home_qb_id"], r["home_qb_name"])):
                p = rosters[season].get(qid) or {}
                birth = p.get("birth_date") or ""
                g.qb[team] = {
                    "name": qname,
                    "jersey": int(_num(p.get("jersey_number", "")) or -1),
                    "birth": date.fromisoformat(birth[:10]) if len(birth) >= 10 else None,
                }
        out.append(g)
    out.sort(key=lambda g: g.kickoff)
    return out


def _nba_cache(season: int) -> "Path":  # noqa: F821
    d = settings.data_dir / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d / f"nba_history_{season}.json"


def nba_games(seasons: tuple[int, ...] = (2024, 2025, 2026)) -> list[HGame]:
    """Finished NBA games of past seasons (ESPN season label = the year it ends)."""
    from .sports import nba

    out: list[HGame] = []
    for season in seasons:
        path = _nba_cache(season)
        if path.exists() and (season < nba.current_season() or time.time() - path.stat().st_mtime < 6 * 3600):
            rows = json.loads(path.read_text())
        else:
            seen: dict[str, dict] = {}
            for team in nba.TEAMS:
                for ev in nba.team_schedule(team, season, store=False):  # one team at a time: big responses
                    comp = ev["competitions"][0]
                    if not comp.get("status", {}).get("type", {}).get("completed"):
                        continue
                    sides = {c["homeAway"]: c for c in comp["competitors"]}
                    try:
                        row = {
                            "id": ev["id"], "date": ev["date"],
                            "away": nba.from_espn(sides["away"]["team"]["abbreviation"]),
                            "home": nba.from_espn(sides["home"]["team"]["abbreviation"]),
                            "away_score": int(float(sides["away"]["score"]["value"] if isinstance(sides["away"]["score"], dict) else sides["away"]["score"])),
                            "home_score": int(float(sides["home"]["score"]["value"] if isinstance(sides["home"]["score"], dict) else sides["home"]["score"])),
                            "neutral": bool(comp.get("neutralSite")),
                            "playoff": (ev.get("seasonType") or {}).get("type") == 3,
                        }
                    except (KeyError, TypeError, ValueError):
                        continue
                    seen[ev["id"]] = row
            rows = sorted(seen.values(), key=lambda r: r["date"])
            path.write_text(json.dumps(rows))
        for r in rows:
            k = datetime.fromisoformat(r["date"].replace("Z", "+00:00"))
            out.append(HGame(
                sport="nba", season=season, game_id=r["id"], day=k.astimezone(nba.ET).date(), kickoff=k,
                away=r["away"], home=r["home"], away_score=r["away_score"], home_score=r["home_score"],
                neutral=r["neutral"], playoff=r["playoff"],
            ))
    out.sort(key=lambda g: g.kickoff)
    _add_nba_rest(out)
    return out


def _add_nba_rest(games: list[HGame]) -> None:
    last: dict[str, date] = {}
    for g in games:
        for team, attr in ((g.away, "away_rest"), (g.home, "home_rest")):
            prev = last.get(team)
            setattr(g, attr, (g.day - prev).days if prev and (g.day - prev).days < 30 else 7)
            last[team] = g.day
