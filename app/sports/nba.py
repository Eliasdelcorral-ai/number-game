"""NBA adapter: schedule, results, team context and lines from ESPN's public site API (free, no key).

  /teams                       team ids
  /teams/{id}/schedule         every game of a team's season, with final scores
  /scoreboard?dates=YYYYMMDD   that day's games: DraftKings lines (open and current) and each
                               team's season leaders (points, rebounds, assists) with jersey numbers
  /injuries                    the current injury report

Season leaders and the injury report only exist "as of now", so the sync saves them per team
whenever they change. A pick then uses the last copy saved before tip-off. A backtest of a game
from before the app started saving gets no leaders or injuries, so nothing from later leaks in.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx
from sqlmodel import Session, select

from ..db import Analysis, Game, OddsSnapshot, engine, utcnow
from .nba_teams import TEAMS, from_espn
from .nba_teams import full_name as nba_full_name
from .nfl import InjuryLine, KeyPlayer, TeamContext, record_schedule_snapshot

log = logging.getLogger(__name__)

ESPN = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba"
ET = ZoneInfo("America/New_York")

SOURCE_LINKS = [
    ("ESPN schedule and scores", "https://www.espn.com/nba/schedule"),
    ("standings", "https://www.espn.com/nba/standings"),
    ("team leaders", "https://www.espn.com/nba/stats"),
    ("injury report", "https://www.espn.com/nba/injuries"),
]
SOURCE_PAGES = {label: url for label, url in SOURCE_LINKS}
LINE_SOURCE = "ESPN (DraftKings line)"

INJURY_STATUSES = {"Out": 1.0, "Doubtful": 0.75, "Questionable": 0.25, "Day-To-Day": 0.25}
LEADER_CATEGORIES = {"points": "points", "rebounds": "rebounds", "assists": "assists"}
SYNC_DAYS_AHEAD = 8

_cache: dict[str, tuple[float, Any]] = {}
_cache_lock = threading.Lock()


class NBAError(RuntimeError):
    pass


def _get(path: str, params: Optional[dict] = None, ttl: float = 1800, store: bool = True) -> Any:
    """GET from ESPN with an in-memory cache. store=False skips the cache (big one-off reads)."""
    key = path + "?" + json.dumps(params or {}, sort_keys=True)
    with _cache_lock:
        hit = _cache.get(key)
        if hit and time.time() - hit[0] < ttl:
            return hit[1]
    try:
        resp = httpx.get(f"{ESPN}{path}", params=params, timeout=20, headers={"User-Agent": "NumberGame/0.1"})
    except httpx.HTTPError as exc:
        raise NBAError(f"could not reach ESPN: {exc}") from exc
    if resp.status_code != 200:
        raise NBAError(f"ESPN returned {resp.status_code} for {path}")
    data = resp.json()
    if store:
        with _cache_lock:
            _cache[key] = (time.time(), data)
    return data


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _when(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _int(v: Any) -> Optional[int]:
    try:
        return int(str(v).replace("+", ""))
    except (TypeError, ValueError):
        return None


def current_season(today: Optional[date] = None) -> int:
    """ESPN names a season by the year it ends: 2026-27 is 2027."""
    today = today or date.today()
    return today.year + 1 if today.month >= 8 else today.year


def team_ids() -> dict[str, str]:
    data = _get("/teams", ttl=86400)
    teams = data["sports"][0]["leagues"][0]["teams"]
    return {from_espn(t["team"]["abbreviation"]): t["team"]["id"] for t in teams}


def game_id(local_date: str, away: str, home: str) -> str:
    return f"nba_{local_date.replace('-', '')}_{away}_{home}"


def _sides(comp: dict) -> dict[str, dict]:
    return {c["homeAway"]: c for c in comp.get("competitors", [])}


def _score(c: dict) -> Optional[int]:
    s = c.get("score")
    if isinstance(s, dict):
        s = s.get("value")
    try:
        return int(float(s))
    except (TypeError, ValueError):
        return None


def team_schedule(team: str, season: int, store: bool = True) -> list[dict]:
    """A team's regular-season and playoff games."""
    tid = team_ids().get(team)
    if not tid:
        return []
    out = []
    for stype in (2, 3):
        data = _get(f"/teams/{tid}/schedule", {"season": season, "seasontype": stype}, ttl=1800, store=store)
        out.extend(data.get("events") or [])
    return out


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


def sync_games(session: Session, season: Optional[int] = None) -> int:
    """Upsert this season's games and scores, then lines, leaders and injuries for the coming days."""
    season = season or current_season()
    seen: dict[str, dict] = {}
    for team in TEAMS:
        for ev in team_schedule(team, season, store=False):  # not cached: 60 big responses an hour
            seen[ev["id"]] = ev
    n = 0
    for ev in seen.values():
        comp = ev["competitions"][0]
        sides = _sides(comp)
        if set(sides) != {"home", "away"}:
            continue
        away, home = from_espn(sides["away"]["team"]["abbreviation"]), from_espn(sides["home"]["team"]["abbreviation"])
        if away not in TEAMS or home not in TEAMS:
            continue  # exhibition opponents
        kickoff = _when(ev["date"])
        local = kickoff.astimezone(ET).date().isoformat()
        gid = game_id(local, away, home)
        g = session.get(Game, gid) or Game(id=gid, sport="nba", season=season, week=0, kickoff=kickoff, local_date=local, away=away, home=home)
        g.kickoff, g.local_date = kickoff, local
        g.game_type = "POST" if (ev.get("seasonType") or {}).get("type") == 3 else "REG"
        status = comp.get("status", {}).get("type", {})
        if status.get("completed"):
            g.away_score, g.home_score = _score(sides["away"]), _score(sides["home"])
        g.stadium = (comp.get("venue") or {}).get("fullName") or g.stadium
        g.updated_at = utcnow()
        session.add(g)
        n += 1
    session.commit()
    try:
        sync_upcoming(session)
    except NBAError:
        log.exception("NBA lines/leaders sync failed")
    return n


def sync_upcoming(session: Session, days: int = SYNC_DAYS_AHEAD) -> None:
    """Lines, season leaders and injuries for games from yesterday through the next `days` days."""
    today = datetime.now(ET).date()
    for i in range(-1, days):
        d = today + timedelta(days=i)
        board = _get("/scoreboard", {"dates": d.strftime("%Y%m%d")}, ttl=900)
        for ev in board.get("events") or []:
            _sync_board_event(session, ev)
    _save_injuries(session)
    session.commit()


def _sync_board_event(session: Session, ev: dict) -> None:
    comp = ev["competitions"][0]
    sides = _sides(comp)
    if set(sides) != {"home", "away"}:
        return
    away, home = from_espn(sides["away"]["team"]["abbreviation"]), from_espn(sides["home"]["team"]["abbreviation"])
    kickoff = _when(ev["date"])
    g = session.get(Game, game_id(kickoff.astimezone(ET).date().isoformat(), away, home))
    if g is None:
        return
    state = comp.get("status", {}).get("type", {}).get("state")
    if state == "post":
        g.away_score, g.home_score = _score(sides["away"]), _score(sides["home"])
        session.add(g)
        return
    if state != "pre":
        return  # in progress: leaders are game stats now, lines are live
    for side, team in (("away", away), ("home", home)):
        leaders = _leaders(sides[side])
        if leaders:
            _save_if_changed(session, "nba_leaders", team, {"team": team, "leaders": leaders})
    odds = (comp.get("odds") or [{}])[0]
    ml = odds.get("moneyline") or {}
    spread = odds.get("pointSpread") or {}

    def line(block: dict, side: str, when: str, field: str) -> Optional[str]:
        return ((block.get(side) or {}).get(when) or {}).get(field)

    away_ml, home_ml = _int(line(ml, "away", "close", "odds")), _int(line(ml, "home", "close", "odds"))
    home_spread = line(spread, "home", "close", "line")
    if away_ml is not None and home_ml is not None:
        has_any = session.exec(select(OddsSnapshot).where(OddsSnapshot.game_id == g.id)).first()
        o_away, o_home = _int(line(ml, "away", "open", "odds")), _int(line(ml, "home", "open", "odds"))
        if not has_any and o_away is not None and o_home is not None:
            o_spread = line(spread, "home", "open", "line")
            session.add(OddsSnapshot(game_id=g.id, source="schedule", away_ml=o_away, home_ml=o_home,
                                     home_spread=float(o_spread) if o_spread else None, taken_at=utcnow() - timedelta(seconds=1)))
        g.away_ml, g.home_ml = away_ml, home_ml
        g.spread_line = -float(home_spread) if home_spread else None
        session.add(g)
        session.flush()
        record_schedule_snapshot(session, g)


def _leaders(competitor: dict) -> list[dict]:
    out = []
    for cat in competitor.get("leaders") or []:
        if cat.get("name") not in ("pointsPerGame", "reboundsPerGame", "assistsPerGame", "points", "rebounds", "assists"):
            continue
        top = (cat.get("leaders") or [{}])[0]
        a = top.get("athlete") or {}
        if not a.get("displayName"):
            continue
        out.append({
            "name": a["displayName"],
            "jersey": _int(a.get("jersey")),
            "position": (a.get("position") or {}).get("abbreviation", ""),
            "stat": (cat.get("shortDisplayName") or cat.get("abbreviation") or cat.get("name", "")).upper(),
            "value": top.get("displayValue", ""),
        })
    return out


def _save_injuries(session: Session) -> None:
    data = _get("/injuries", ttl=900)
    by_team: dict[str, list[dict]] = {t: [] for t in TEAMS}
    for block in data.get("injuries") or []:
        for i in block.get("injuries") or []:
            a = i.get("athlete") or {}
            team = from_espn(((a.get("team") or {}).get("abbreviation")) or "")
            if team not in by_team:
                continue
            by_team[team].append({
                "name": a.get("displayName", ""),
                "position": (a.get("position") or {}).get("abbreviation", ""),
                "status": i.get("status", ""),
                "injury": " ".join(x for x in ((i.get("details") or {}).get("type"), (i.get("details") or {}).get("detail")) if x),
            })
    for team, rows in by_team.items():
        _save_if_changed(session, "nba_injuries", team, {"team": team, "injuries": sorted(rows, key=lambda r: r["name"])})


def _save_if_changed(session: Session, kind: str, key: str, payload: dict) -> None:
    last = session.exec(select(Analysis).where(Analysis.kind == kind, Analysis.key == key).order_by(Analysis.created_at.desc())).first()
    body = json.dumps(payload, sort_keys=True)
    if last and json.dumps(last.payload, sort_keys=True) == body:
        return
    session.add(Analysis(kind=kind, key=key, payload_json=body))


def _saved_as_of(kind: str, team: str, as_of: datetime) -> tuple[Optional[dict], Optional[datetime], bool]:
    """(payload, saved_at, before) — the last copy saved before `as_of`, else the earliest copy."""
    with Session(engine) as s:
        rows = s.exec(select(Analysis).where(Analysis.kind == kind, Analysis.key == team).order_by(Analysis.created_at)).all()
    before = [r for r in rows if _aware(r.created_at) <= _aware(as_of)]
    if before:
        return before[-1].payload, _aware(before[-1].created_at), True
    if rows:
        return rows[0].payload, _aware(rows[0].created_at), False
    return None, None, False


# ---------------------------------------------------------------------------
# Team context as of tip-off
# ---------------------------------------------------------------------------


def team_context(game: Game, side: str) -> TeamContext:
    team = game.home if side == "home" else game.away
    ctx = TeamContext(team=team, team_name=nba_full_name(team), sources=dict(SOURCE_PAGES))
    kickoff = _aware(game.kickoff)

    # Results come from the games the sync already stored, so this needs no network.
    with Session(engine) as sess:
        rows = sess.exec(
            select(Game).where(
                Game.sport == "nba", Game.season == game.season, Game.kickoff < kickoff,
                (Game.home == team) | (Game.away == team),
            )
        ).all()
    results = []
    for r in rows:
        if not r.is_final or r.id == game.id:
            continue
        mine, theirs = (r.home_score, r.away_score) if r.home == team else (r.away_score, r.home_score)
        results.append((_aware(r.kickoff), "W" if mine > theirs else "L"))
    seq = [r for _, r in sorted(results)]
    ctx.wins, ctx.losses = seq.count("W"), seq.count("L")
    ctx.last5 = list(reversed(seq[-5:]))
    if seq:
        run = 0
        for r in reversed(seq):
            if r != seq[-1]:
                break
            run += 1
        ctx.streak = run if seq[-1] == "W" else -run

    # Only leaders saved before tip-off count. A copy saved later knows games played after this
    # one, so a past game the app never saw gets no jersey numbers rather than borrowed ones.
    leaders, _, before = _saved_as_of("nba_leaders", team, kickoff)
    if not before:
        # Never use a copy saved after the game. Rebuild the leaders from the box scores of
        # the team's games before this one instead.
        try:
            leaders = {"leaders": box_leaders(team, game.season, kickoff)}
        except NBAError:
            log.exception("could not rebuild leaders for %s", team)
            leaders = None
    births = birth_dates(team)
    seen = set()
    for p in (leaders or {}).get("leaders", []):
        if p["name"] in seen:
            continue
        seen.add(p["name"])
        note = f"team leader in {p['stat']} ({p['value']})"
        ctx.key_players.append(KeyPlayer(p["name"], p.get("position", ""), p.get("jersey"), note, births.get(p["name"])))
        if len(ctx.key_players) == 3:
            break

    inj, _, inj_before = _saved_as_of("nba_injuries", team, kickoff)
    if inj and inj_before:
        key_names = {p.name for p in ctx.key_players}
        for i in inj.get("injuries", []):
            if i["status"] in INJURY_STATUSES:
                ctx.injuries.append(InjuryLine(i["name"], i["position"], i["status"], i["injury"], i["name"] in key_names))
    return ctx


def birth_dates(team: str) -> dict[str, str]:
    """Player name -> birth date (YYYY-MM-DD) from the current roster. Birth dates never change,
    so using today's roster for a past game leaks nothing; traded players are simply missing."""
    tid = team_ids().get(team)
    if not tid:
        return {}
    try:
        data = _get(f"/teams/{tid}/roster", ttl=86400)
    except NBAError:
        return {}
    return {a["displayName"]: a["dateOfBirth"][:10] for a in data.get("athletes") or [] if a.get("displayName") and a.get("dateOfBirth")}


def _box(event_id: str) -> Optional[dict]:
    """A finished game's box score lines, saved once: {"players": [{team, name, jersey, pts, reb, ast}]}."""
    with Session(engine) as s:
        row = s.exec(select(Analysis).where(Analysis.kind == "nba_box", Analysis.key == event_id)).first()
        if row:
            return row.payload
    data = _get("/summary", {"event": event_id}, ttl=86400)
    players = []
    for t in (data.get("boxscore") or {}).get("players") or []:
        team = from_espn((t.get("team") or {}).get("abbreviation") or "")
        for st in t.get("statistics") or []:
            names = st.get("names") or st.get("keys") or []
            idx = {n.upper(): i for i, n in enumerate(names)}
            for a in st.get("athletes") or []:
                vals = a.get("stats") or []
                if not vals or "PTS" not in idx:
                    continue  # did not play
                def num(key: str) -> float:
                    try:
                        return float(vals[idx[key]])
                    except (KeyError, IndexError, ValueError):
                        return 0.0
                ath = a.get("athlete") or {}
                players.append({"team": team, "name": ath.get("displayName", ""), "jersey": _int(ath.get("jersey")),
                                "pts": num("PTS"), "reb": num("REB"), "ast": num("AST")})
    payload = {"players": players}
    with Session(engine) as s:
        if not s.exec(select(Analysis).where(Analysis.kind == "nba_box", Analysis.key == event_id)).first():
            s.add(Analysis(kind="nba_box", key=event_id, payload_json=json.dumps(payload)))
            s.commit()
    return payload


def box_leaders(team: str, season: int, before: datetime) -> list[dict]:
    """Per-game points, rebounds and assists leaders from the team's box scores before `before`."""
    totals: dict[str, dict] = {}
    for ev in team_schedule(team, season):
        comp = ev["competitions"][0]
        if _when(ev["date"]) >= before or not comp.get("status", {}).get("type", {}).get("completed"):
            continue
        box = _box(ev["id"]) or {}
        for p in box.get("players", []):
            if p["team"] != team:
                continue
            t = totals.setdefault(p["name"], {"name": p["name"], "jersey": p["jersey"], "g": 0, "pts": 0.0, "reb": 0.0, "ast": 0.0})
            t["g"] += 1
            t["jersey"] = p["jersey"] if p["jersey"] is not None else t["jersey"]
            for k in ("pts", "reb", "ast"):
                t[k] += p[k]
    if not totals:
        return []
    most = max(t["g"] for t in totals.values())
    regulars = [t for t in totals.values() if t["g"] >= max(1, most // 2)]  # skip players with few games
    out = []
    for key, label in (("pts", "PPG"), ("reb", "RPG"), ("ast", "APG")):
        top = max(regulars, key=lambda t: t[key] / t["g"])
        out.append({"name": top["name"], "jersey": top["jersey"], "position": "", "stat": label, "value": f"{top[key] / top['g']:.1f}"})
    return out


def injury_load(ctx: TeamContext) -> float:
    """Weighted count of players listed Out/Doubtful/Questionable/Day-To-Day. Key players count triple."""
    return sum(INJURY_STATUSES.get(i.status, 0) * (3 if i.key_player else 1) for i in ctx.injuries)
