"""The live game-page endpoint and when a game counts as live (no network)."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlmodel import Session

from app import live, main
from app.db import Game, engine, init_db

NOW = datetime(2026, 12, 22, 3, 0, tzinfo=timezone.utc)


def game(kickoff, final=False):
    return Game(id="2026_16_HOU_PHI", sport="nfl", season=2026, week=16, kickoff=kickoff, local_date="2026-12-24",
                away="HOU", home="PHI", away_score=20 if final else None, home_score=17 if final else None)


def test_is_live_window():
    assert live.is_live(game(NOW + timedelta(days=2)), NOW)
    assert live.is_live(game(NOW - timedelta(hours=2)), NOW)  # in progress
    assert not live.is_live(game(NOW + timedelta(days=9)), NOW)
    assert not live.is_live(game(NOW - timedelta(hours=6)), NOW)
    assert not live.is_live(game(NOW - timedelta(hours=2), final=True), NOW)


def test_live_endpoint_renders_trades(monkeypatch):
    init_db()
    with Session(engine) as s:
        s.merge(game(datetime.now(timezone.utc) + timedelta(days=2)))
        s.commit()
    trade = {"source": "Kalshi", "team": "HOU", "outcome": "PHI", "side": "BUY NO", "usd": 25_000.0, "price": 0.75,
             "timestamp": int(datetime.now(timezone.utc).timestamp()), "trader": "anonymous", "profile_url": "",
             "source_url": "https://api.elections.kalshi.com/trade-api/v2/markets/trades?ticker=X", "label": "", "block_trade": True}
    pm = {"found": True, "source": "Polymarket", "url": "https://polymarket.com/event/x", "prob": {"HOU": 0.74, "PHI": 0.26}, "cash_total": 100}
    ks = {"found": True, "source": "Kalshi", "url": "https://api.elections.kalshi.com/x", "prob": {"HOU": 0.75, "PHI": 0.25},
          "cash_total": 30_000, "flow": {"HOU": {"usd": 25_000, "trades": 1}, "PHI": {"usd": 5_000, "trades": 4}},
          "big_trades": [trade], "whales": [], "latest_trades": [trade]}
    from app.sources.markets import combine

    fake = {"ready": True, "refreshing": False, "updated": datetime.now(timezone.utc), "polymarket": pm, "kalshi": ks,
            "markets": combine({"Polymarket": pm, "Kalshi": ks}, "HOU", "PHI")}
    monkeypatch.setattr(live, "snapshot", lambda g: fake)
    monkeypatch.setattr(main, "_pick_for", lambda s, g, **kw: None)
    c = TestClient(main.app)
    c.post("/signup", data={"email": "live-test@example.com", "password": "password123", "adult": "yes"})
    d = c.get("/game/2026_16_HOU_PHI/live").json()
    assert d["live"] is True and d["pick"] is None
    html = d["bigmoney"]
    assert "Win chance · Kalshi" in html and "Win chance · Polymarket" in html
    assert "$25,000" in html and "PHI No at 75¢" in html and "block trade" in html
    assert "Latest trades" in html and "Live" in html
    page = c.get("/game/2026_16_HOU_PHI")
    assert page.status_code == 200 and "/game/2026_16_HOU_PHI/live" in page.text


def test_elo_math():
    from datetime import date, datetime, timezone

    from app.history import HGame
    from app.ratings import Elo, EloSettings, expected

    assert expected(0) == 0.5 and round(expected(400), 3) == 0.909
    e = Elo(EloSettings(k=20, home=0, carry=0.5))
    g = HGame("nba", 2026, "x", date(2026, 1, 1), datetime(2026, 1, 1, tzinfo=timezone.utc), "A", "H", 110, 100)
    e.update(g)
    assert e.r["A"] > 1500 > e.r["H"] and round(e.r["A"] + e.r["H"]) == 3000
    # Half of the distance from 1500 carries into the next season.
    before = e.r["A"] - 1500
    assert round(e.rating("A", 2027) - 1500, 6) == round(before * 0.5, 6)
    g2 = HGame("nba", 2026, "y", date(2026, 1, 2), datetime(2026, 1, 2, tzinfo=timezone.utc), "A", "H", 1, 1, away_rest=1, home_rest=3)
    assert Elo(EloSettings(20, 0, 0.5, rest_pts=10, b2b_pts=60)).prob(g2) < 0.5


def test_prune_keeps_newest_and_recent(tmp_path, monkeypatch):
    from datetime import timedelta

    from sqlmodel import Session, SQLModel, create_engine, select

    from app import jobs
    from app.db import Analysis, utcnow

    eng = create_engine(f"sqlite:///{tmp_path / 'p.db'}")
    SQLModel.metadata.create_all(eng)
    now = utcnow()
    with Session(eng) as s:
        for h in (100, 80, 60, 1):  # game A: three old copies and one recent
            s.add(Analysis(kind="kalshi", key="A", payload_json="{}", created_at=now - timedelta(hours=h)))
        for h in (90, 70):  # game B: only old copies; the newest must stay
            s.add(Analysis(kind="polymarket", key="B", payload_json="{}", created_at=now - timedelta(hours=h)))
        s.add(Analysis(kind="patterns", key="A", payload_json="{}", created_at=now - timedelta(hours=500)))
        s.commit()
        assert jobs.prune_snapshots(s) == 4
        left = sorted((r.kind, r.key, round((now - r.created_at).total_seconds() / 3600)) for r in s.exec(select(Analysis)))
        assert left == [("kalshi", "A", 1), ("patterns", "A", 500), ("polymarket", "B", 70)]
