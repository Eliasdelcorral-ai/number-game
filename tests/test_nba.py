"""NBA adapter against sample ESPN responses (no network)."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, select

from app.db import Analysis, Game, OddsSnapshot, engine, init_db
from app.sources import kalshi, polymarket
from app.sports import nba
from app.sports.base import team_name

TEAMS = {"sports": [{"leagues": [{"teams": [{"team": {"id": "28", "abbreviation": "TOR"}}, {"team": {"id": "27", "abbreviation": "WSH"}}]}]}]}


def ev(eid, when, away, home, a_score=None, h_score=None, done=False):
    return {
        "id": eid, "date": when, "seasonType": {"type": 2},
        "competitions": [{
            "status": {"type": {"completed": done, "state": "post" if done else "pre"}},
            "venue": {"fullName": "Capital One Arena"},
            "competitors": [
                {"homeAway": "away", "team": {"abbreviation": away}, "score": {"value": a_score} if a_score is not None else None},
                {"homeAway": "home", "team": {"abbreviation": home}, "score": {"value": h_score} if h_score is not None else None},
            ],
        }],
    }


FUTURE = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
FUTURE_S = FUTURE.strftime("%Y-%m-%dT%H:%MZ")
SCHEDULE = [
    ev("1", "2026-11-01T23:00Z", "TOR", "WSH", 100, 90, True),   # TOR W
    ev("2", "2026-11-03T23:00Z", "WSH", "TOR", 101, 99, True),   # WAS W
    ev("3", "2026-11-05T23:00Z", "TOR", "WSH", 95, 110, True),   # WAS W
    ev("4", FUTURE_S, "TOR", "WSH"),
]


def board_event():
    e = ev("4", FUTURE_S, "TOR", "WSH")
    comp = e["competitions"][0]
    comp["competitors"][0]["leaders"] = [{"name": "pointsPerGame", "shortDisplayName": "PPG", "leaders": [
        {"displayValue": "19.8", "athlete": {"displayName": "RJ Barrett", "jersey": "9", "position": {"abbreviation": "F"}}}]}]
    comp["competitors"][1]["leaders"] = [{"name": "pointsPerGame", "shortDisplayName": "PPG", "leaders": [
        {"displayValue": "24.7", "athlete": {"displayName": "Anthony Davis", "jersey": "23", "position": {"abbreviation": "F"}}}]}]
    comp["odds"] = [{
        "moneyline": {"away": {"open": {"odds": "-110"}, "close": {"odds": "-120"}},
                      "home": {"open": {"odds": "-110"}, "close": {"odds": "+100"}}},
        "pointSpread": {"home": {"open": {"line": "+1.0"}, "close": {"line": "+1.5"}}},
    }]
    return e


INJURIES = {"injuries": [{"injuries": [
    {"status": "Out", "details": {"type": "Knee", "detail": "Sprain"},
     "athlete": {"displayName": "Anthony Davis", "position": {"abbreviation": "F"}, "team": {"abbreviation": "WSH"}}},
]}]}


@pytest.fixture()
def fake_espn(monkeypatch):
    def get(path, params=None, ttl=0, store=True):
        if path == "/teams":
            return TEAMS
        if path.endswith("/schedule"):
            return {"events": SCHEDULE if params["seasontype"] == 2 else []}
        if path == "/scoreboard":
            return {"events": [board_event()] if params["dates"] == FUTURE.astimezone(nba.ET).strftime("%Y%m%d") else []}
        if path == "/injuries":
            return INJURIES
        if path.endswith("/roster"):
            return {"athletes": [{"displayName": "Anthony Davis", "dateOfBirth": "1993-03-11T08:00Z"}]}
        if path == "/summary":
            return {"boxscore": {"players": []}}
        raise AssertionError(path)

    monkeypatch.setattr(nba, "_get", get)
    monkeypatch.setattr(nba, "TEAMS", {"TOR": "Toronto Raptors", "WAS": "Washington Wizards"})
    init_db()


def test_sync_context_lines_and_injuries(fake_espn):
    with Session(engine) as s:
        assert nba.sync_games(s, 2027) == 4
        local = FUTURE.astimezone(nba.ET).date().isoformat()
        g = s.get(Game, nba.game_id(local, "TOR", "WAS"))
        assert g and g.sport == "nba" and g.home == "WAS" and not g.is_final
        assert (g.away_ml, g.home_ml, g.spread_line) == (-120, 100, -1.5)
        snaps = s.exec(select(OddsSnapshot).where(OddsSnapshot.game_id == g.id).order_by(OddsSnapshot.taken_at)).all()
        assert [(x.away_ml, x.home_ml) for x in snaps] == [(-110, -110), (-120, 100)]  # opening line, then current
        assert s.get(Game, nba.game_id("2026-11-03", "WAS", "TOR")).home_score == 99
        assert s.exec(select(Analysis).where(Analysis.kind == "nba_leaders")).first()

    ctx = nba.team_context(g, "home")
    assert (ctx.wins, ctx.losses, ctx.streak) == (2, 1, 2) and ctx.last5 == ["W", "W", "L"]
    assert ctx.key_players[0].name == "Anthony Davis" and ctx.key_players[0].jersey == 23
    assert ctx.injuries[0].key_player and nba.injury_load(ctx) == 3.0
    away = nba.team_context(g, "away")
    assert (away.wins, away.losses, away.streak) == (1, 2, -2)


def test_saving_twice_stores_one_copy(fake_espn):
    with Session(engine) as s:
        nba.sync_games(s, 2027)
        nba.sync_games(s, 2027)
        rows = s.exec(select(Analysis).where(Analysis.kind == "nba_injuries", Analysis.key == "WAS")).all()
        assert len(rows) == 1


def test_names_and_market_ids():
    assert team_name("PHI", "nba") == "Philadelphia 76ers" and team_name("PHI", "nfl") == "Philadelphia Eagles"
    ko = datetime(2026, 12, 23, 0, 0, tzinfo=timezone.utc)
    assert polymarket._slug_guesses("TOR", "WAS", "2026-12-22", ko, "nba")[0] == "nba-tor-was-2026-12-22"
    assert kalshi.event_tickers("TOR", "WAS", "2026-12-22", ko, "nba")[0] == "KXNBAGAME-26DEC22TORWAS"
    assert polymarket.team_for("Trail Blazers", ("POR", "SAS"), "nba") == "POR"
    assert polymarket.team_for("76ers", ("PHI", "NYK"), "nba") == "PHI"
