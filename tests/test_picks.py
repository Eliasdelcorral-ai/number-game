from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel import Session, SQLModel, create_engine

from app import picks
from app.db import Game


@pytest.fixture()
def session(tmp_path):
    engine = create_engine(f"sqlite:///{tmp_path}/p.db")
    SQLModel.metadata.create_all(engine)
    with Session(engine) as s:
        yield s


def fake_analysis(winner="KC", loser="NE", favorite="KC", gap=10.0):
    w = 50 + gap / 2
    return {
        "favorite": favorite,
        "money": {},
        "result": {
            "winner": winner, "loser": loser, "low_confidence": gap < 5, "tiebreak": False, "gap": gap,
            "scores": {winner: {"total": w}, loser: {"total": 100 - w}}, "reasons": [], "part_notes": {},
        },
    }


@pytest.fixture()
def game(session):
    g = Game(id="2026_15_NE_KC", sport="nfl", season=2026, week=15, kickoff=datetime(2026, 12, 22, 1, 15, tzinfo=timezone.utc),
             local_date="2026-12-21", away="NE", home="KC")
    session.add(g)
    session.commit()
    return g


def test_pick_locks_and_never_changes(session, game, monkeypatch):
    before = game.kickoff - timedelta(hours=1)
    monkeypatch.setattr(picks, "analyze_game", lambda *a, **k: fake_analysis("KC", "NE"))
    p = picks.lock_pick(session, game, now=before)
    assert p.locked and p.winner == "KC" and p.favorite == "KC"
    # Inputs change after the lock: the pick must not.
    monkeypatch.setattr(picks, "analyze_game", lambda *a, **k: fake_analysis("NE", "KC"))
    assert picks.upsert_pick(session, game, now=before + timedelta(minutes=5)).winner == "KC"


def test_no_new_picks_after_kickoff(session, game, monkeypatch):
    monkeypatch.setattr(picks, "analyze_game", lambda *a, **k: fake_analysis())
    with pytest.raises(picks.PickClosed):
        picks.upsert_pick(session, game, now=game.kickoff + timedelta(minutes=1))


def test_grading_and_favorite_baseline(session, game, monkeypatch):
    monkeypatch.setattr(picks, "analyze_game", lambda *a, **k: fake_analysis("NE", "KC", favorite="KC", gap=2))
    picks.lock_pick(session, game, now=game.kickoff - timedelta(hours=2))
    assert picks.grade_picks(session) == 0  # not final yet
    game.away_score, game.home_score = 24, 20
    session.add(game)
    session.commit()
    assert picks.grade_picks(session) == 1
    p = picks.get_pick(session, game.id)
    assert p.result == "W" and p.favorite_result == "L" and p.low_confidence
    s = picks.record_summary(session)
    assert s["overall"]["w"] == 1 and s["favorite"]["l"] == 1
    assert s["by_sport"]["nfl"]["low"]["w"] == 1


def test_backtests_are_separate(session, game, monkeypatch):
    monkeypatch.setattr(picks, "analyze_game", lambda *a, **k: fake_analysis())
    p = picks.lock_pick(session, game, backtest=True)
    assert p.backtest and p.locked_at < game.kickoff
    game.away_score, game.home_score = 10, 30
    session.add(game)
    session.commit()
    picks.grade_picks(session)
    assert picks.record_summary(session)["count"] == 0
    assert picks.record_summary(session, backtest=True)["overall"]["w"] == 1


def test_lock_window(session, game):
    assert picks.due_for_lock(session, now=game.kickoff - timedelta(minutes=10)) == [game]
    assert picks.due_for_lock(session, now=game.kickoff - timedelta(hours=2)) == []
