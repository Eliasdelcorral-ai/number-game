"""NFL adapter backed by free nflverse data files (schedule, rosters, weekly stats, injuries).

Everything is read "as of kickoff": records, form and player usage only count games played
before the one being analysed, so a pick for a past game uses no information from after it.
"""

from __future__ import annotations

import csv
import io
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

import httpx
from sqlmodel import Session, select

from ..config import settings
from ..db import Game, OddsSnapshot, utcnow
from ..numerology import TeamNumbers
from .nfl_teams import full_name

log = logging.getLogger(__name__)

NFLVERSE = "https://github.com/nflverse/nflverse-data/releases/download"
ET = ZoneInfo("America/New_York")

FILES = {
    "schedule": ("schedules/games.csv", 3 * 3600),
    "roster": ("rosters/roster_{season}.csv", 24 * 3600),
    "weekly": ("stats_player/stats_player_week_{season}.csv", 12 * 3600),
    "injuries": ("injuries/injuries_{season}.csv", 6 * 3600),
}

SOURCE_PAGES = {
    "schedule": "https://github.com/nflverse/nflverse-data/releases/tag/schedules",
    "roster": "https://github.com/nflverse/nflverse-data/releases/tag/rosters",
    "weekly": "https://github.com/nflverse/nflverse-data/releases/tag/stats_player",
    "injuries": "https://github.com/nflverse/nflverse-data/releases/tag/injuries",
}

SKILL_POSITIONS = {"RB", "WR", "TE", "FB"}
INJURY_STATUSES = {"Out": 1.0, "Doubtful": 0.75, "Questionable": 0.25}

_memo: dict[str, tuple[float, list[dict[str, str]]]] = {}


def _cache_dir() -> Path:
    d = settings.data_dir / "cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def load_csv(kind: str, season: Optional[int] = None) -> list[dict[str, str]]:
    """Download (with an on-disk TTL cache) and parse one nflverse CSV."""
    rel, ttl = FILES[kind]
    rel = rel.format(season=season)
    path = _cache_dir() / rel.replace("/", "__")
    fresh = path.exists() and (time.time() - path.stat().st_mtime) < ttl
    if not fresh:
        try:
            resp = httpx.get(f"{NFLVERSE}/{rel}", follow_redirects=True, timeout=60)
            resp.raise_for_status()
            path.write_bytes(resp.content)
        except httpx.HTTPError as exc:
            if not path.exists():
                raise RuntimeError(f"could not download nflverse {rel}: {exc}") from exc
            log.warning("using stale %s: %s", rel, exc)
    mtime = path.stat().st_mtime
    cached = _memo.get(str(path))
    if cached and cached[0] == mtime:
        return cached[1]
    rows = list(csv.DictReader(io.StringIO(path.read_text(encoding="utf-8"))))
    _memo[str(path)] = (mtime, rows)
    return rows


def _int(v: str | None) -> Optional[int]:
    try:
        return int(float(v)) if v not in (None, "", "NA") else None
    except ValueError:
        return None


def _float(v: str | None) -> Optional[float]:
    try:
        return float(v) if v not in (None, "", "NA") else None
    except ValueError:
        return None


def current_season(today: Optional[date] = None) -> int:
    today = today or date.today()
    return today.year if today.month >= 3 else today.year - 1


def kickoff_utc(gameday: str, gametime: str) -> datetime:
    hh, mm = (gametime or "13:00").split(":")[:2]
    local = datetime.fromisoformat(gameday).replace(hour=int(hh), minute=int(mm), tzinfo=ET)
    return local.astimezone(timezone.utc)


def schedule_rows(season: int) -> list[dict[str, str]]:
    return [r for r in load_csv("schedule") if r["season"] == str(season)]


def sync_games(session: Session, season: Optional[int] = None) -> int:
    """Upsert this season's games. Also stores the schedule feed's lines as a reference snapshot."""
    season = season or current_season()
    n = 0
    for r in schedule_rows(season):
        g = session.get(Game, r["game_id"]) or Game(
            id=r["game_id"], sport="nfl", season=season, week=0, kickoff=utcnow(), local_date="", away="", home=""
        )
        g.week = int(r["week"])
        g.game_type = r["game_type"]
        g.kickoff = kickoff_utc(r["gameday"], r["gametime"])
        g.local_date = r["gameday"]
        g.away, g.home = r["away_team"], r["home_team"]
        g.away_score, g.home_score = _int(r["away_score"]), _int(r["home_score"])
        g.away_ml, g.home_ml = _int(r["away_moneyline"]), _int(r["home_moneyline"])
        g.spread_line = _float(r["spread_line"])
        g.away_qb_id, g.home_qb_id = r.get("away_qb_id") or None, r.get("home_qb_id") or None
        g.stadium = r.get("stadium") or None
        g.updated_at = utcnow()
        session.add(g)
        n += 1
    session.commit()
    return n


def record_schedule_snapshot(session: Session, game: Game) -> None:
    """Keep the schedule feed's moneyline as a 'schedule' snapshot when no live odds exist yet."""
    if game.away_ml is None or game.home_ml is None:
        return
    last = session.exec(
        select(OddsSnapshot)
        .where(OddsSnapshot.game_id == game.id, OddsSnapshot.source == "schedule")
        .order_by(OddsSnapshot.taken_at.desc())
    ).first()
    spread = -game.spread_line if game.spread_line is not None else None
    if last and (last.away_ml, last.home_ml, last.home_spread) == (game.away_ml, game.home_ml, spread):
        return
    session.add(
        OddsSnapshot(game_id=game.id, source="schedule", away_ml=game.away_ml, home_ml=game.home_ml, home_spread=spread)
    )
    session.commit()


# ---------------------------------------------------------------------------
# Team context as of kickoff
# ---------------------------------------------------------------------------


@dataclass
class KeyPlayer:
    name: str
    position: str
    jersey: Optional[int]
    note: str
    birth_date: Optional[str] = None  # YYYY-MM-DD


@dataclass
class InjuryLine:
    name: str
    position: str
    status: str
    injury: str
    key_player: bool


@dataclass
class TeamContext:
    team: str
    team_name: str = ""
    wins: int = 0
    losses: int = 0
    ties: int = 0
    streak: int = 0
    last5: list[str] = field(default_factory=list)  # most recent first, "W"/"L"/"T"
    key_players: list[KeyPlayer] = field(default_factory=list)
    injuries: list[InjuryLine] = field(default_factory=list)
    sources: dict[str, str] = field(default_factory=lambda: dict(SOURCE_PAGES))

    @property
    def record(self) -> str:
        return f"{self.wins}-{self.losses}" + (f"-{self.ties}" if self.ties else "")

    @property
    def streak_text(self) -> str:
        if not self.streak:
            return "none"
        return f"{'W' if self.streak > 0 else 'L'}{abs(self.streak)}"

    def numbers(self) -> TeamNumbers:
        return TeamNumbers(
            team=self.team,
            jerseys=[(p.name, p.jersey) for p in self.key_players if p.jersey is not None],
            name=self.team_name,
            births=[(p.name, date.fromisoformat(p.birth_date[:10])) for p in self.key_players if p.birth_date],
            wins=self.wins,
            losses=self.losses,
            ties=self.ties,
            streak=self.streak,
        )


def _results_before(team: str, game: Game) -> list[str]:
    """Results for `team` this season before `game`, oldest first."""
    out: list[tuple[datetime, str]] = []
    for r in schedule_rows(game.season):
        if team not in (r["home_team"], r["away_team"]) or r["game_id"] == game.id:
            continue
        hs, as_ = _int(r["home_score"]), _int(r["away_score"])
        if hs is None or as_ is None:
            continue
        ko = kickoff_utc(r["gameday"], r["gametime"])
        if ko >= game.kickoff:
            continue
        mine, theirs = (hs, as_) if r["home_team"] == team else (as_, hs)
        out.append((ko, "W" if mine > theirs else "L" if mine < theirs else "T"))
    return [res for _, res in sorted(out)]


def _roster_index(season: int) -> dict[str, dict[str, str]]:
    return {r["gsis_id"]: r for r in load_csv("roster", season) if r.get("gsis_id")}


def team_context(game: Game, side: str) -> TeamContext:
    team = game.home if side == "home" else game.away
    ctx = TeamContext(team=team, team_name=full_name(team))

    results = _results_before(team, game)
    ctx.wins, ctx.losses, ctx.ties = results.count("W"), results.count("L"), results.count("T")
    ctx.last5 = list(reversed(results[-5:]))
    if results:
        last = results[-1]
        run = 0
        for res in reversed(results):
            if res != last:
                break
            run += 1
        ctx.streak = run if last == "W" else -run if last == "L" else 0

    roster = _roster_index(game.season)

    def jersey_for(pid: str) -> Optional[int]:
        return _int(roster.get(pid, {}).get("jersey_number"))

    qb_id = game.home_qb_id if side == "home" else game.away_qb_id
    if qb_id and qb_id in roster:
        r = roster[qb_id]
        ctx.key_players.append(KeyPlayer(r["full_name"], "QB", jersey_for(qb_id), "listed starting QB", r.get("birth_date") or None))

    # Top two skill players by scrimmage yards in games before this week.
    totals: dict[str, list] = {}
    for r in load_csv("weekly", game.season):
        if r["team"] != team or r["position"] not in SKILL_POSITIONS:
            continue
        wk = _int(r["week"]) or 0
        if wk >= game.week:
            continue
        yards = (_int(r["rushing_yards"]) or 0) + (_int(r["receiving_yards"]) or 0)
        t = totals.setdefault(r["player_id"], [r["player_display_name"], r["position"], 0])
        t[2] += yards
    for pid, (name, pos, yards) in sorted(totals.items(), key=lambda kv: -kv[1][2])[:2]:
        ctx.key_players.append(
            KeyPlayer(name, pos, jersey_for(pid), f"{yards} scrimmage yards this season", roster.get(pid, {}).get("birth_date") or None)
        )

    key_names = {p.name for p in ctx.key_players}
    for r in load_csv("injuries", game.season):
        if r["team"] != team or _int(r["week"]) != game.week:
            continue
        status = r.get("report_status") or ""
        if status not in INJURY_STATUSES:
            continue
        ctx.injuries.append(
            InjuryLine(
                name=r["full_name"],
                position=r["position"],
                status=status,
                injury=r.get("report_primary_injury") or "",
                key_player=r["full_name"] in key_names,
            )
        )
    return ctx


def injury_load(ctx: TeamContext) -> float:
    """Weighted count of players listed Out/Doubtful/Questionable. Key players count triple."""
    return sum(INJURY_STATUSES[i.status] * (3 if i.key_player else 1) for i in ctx.injuries)
