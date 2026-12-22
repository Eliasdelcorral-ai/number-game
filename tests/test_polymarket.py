"""Polymarket client against sample responses shaped like the public APIs (no network)."""

import json
from datetime import datetime, timezone

from app.sources import polymarket as pm

KICKOFF = datetime(2026, 12, 25, 1, 15, tzinfo=timezone.utc)
T0 = int(datetime(2026, 12, 23, tzinfo=timezone.utc).timestamp())  # inside the 72-hour window

EVENT = {
    "slug": "nfl-hou-phi-2026-12-25",
    "title": "Texans vs. Eagles",
    "markets": [
        {"question": "Texans vs. Eagles: O/U 44.5", "outcomes": json.dumps(["Over", "Under"]), "conditionId": "0xtotal",
         "clobTokenIds": json.dumps(["9", "10"]), "outcomePrices": json.dumps(["0.5", "0.5"]), "volumeNum": 900000},
        {"question": "Texans vs. Eagles", "sportsMarketType": "moneyline", "outcomes": json.dumps(["Texans", "Eagles"]),
         "conditionId": "0xml", "clobTokenIds": json.dumps(["111", "222"]), "outcomePrices": json.dumps(["0.74", "0.26"]),
         "volumeNum": 2500000},
    ],
}

TRADES = [
    {"proxy_wallet": "0xabc0000000000000000000000000000000000def", "side": "BUY", "outcome": "Texans", "size": 8_000_000,
     "price": 0.70, "timestamp": T0 + 100, "name": "bigfish", "pseudonym": "Bold-Whale", "transaction_hash": "0xtx1"},
    {"proxy_wallet": "0x1", "side": "BUY", "outcome": "Eagles", "size": 50_000, "price": 0.30, "timestamp": T0 + 200,
     "name": "", "pseudonym": "Calm-Otter", "transaction_hash": "0xtx2"},
    {"proxy_wallet": "0x2", "side": "SELL", "outcome": "Texans", "size": 100, "price": 0.72, "timestamp": T0 + 300,
     "name": "", "pseudonym": "x", "transaction_hash": "0xtx3"},
    {"proxy_wallet": "0x3", "side": "BUY", "outcome": "Eagles", "size": 2_000_000, "price": 0.60,
     "timestamp": int(KICKOFF.timestamp()) + 600, "name": "late", "pseudonym": "", "transaction_hash": "0xtx4"},
]

def _hist(points):
    return {"data": [{"timestamp": t, "price": p, "resolution_seconds": 0} for t, p in points],
            "pagination": {"has_more": False, "next_cursor": None}}


HISTORY = {
    "111": _hist([(T0, 0.66), (T0 + 500, 0.74), (int(KICKOFF.timestamp()) + 900, 0.20)]),
    "222": _hist([(T0, 0.34), (T0 + 500, 0.26), (int(KICKOFF.timestamp()) + 900, 0.80)]),
}


def fake_get(url, params):
    if url.endswith("/events/slug/nfl-hou-phi-2026-12-25"):
        return EVENT
    if "/events/slug/" in url:
        return None
    if url.endswith("/v2/trades"):
        assert params["condition_id"] == "0xml"
        if "cursor" not in params:
            return {"data": TRADES[:2], "pagination": {"has_more": True, "next_cursor": "c2"}}
        return {"data": TRADES[2:], "pagination": {"has_more": False, "next_cursor": None}}
    if url.endswith("/v2/prices-history"):
        return HISTORY[params["token_id"]]
    if url.endswith("/events"):
        return []
    raise AssertionError(url)


def test_finds_the_moneyline_market_not_the_total():
    m = pm.find_game_market("HOU", "PHI", "2026-12-24", KICKOFF, fake_get)
    assert m.condition_id == "0xml"
    assert m.teams == {"Texans": "HOU", "Eagles": "PHI"}
    assert m.url == "https://polymarket.com/event/nfl-hou-phi-2026-12-25"


def test_snapshot_before_kickoff_ignores_later_trades_and_prices():
    snap = pm.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, cutoff=KICKOFF, get=fake_get)
    assert snap["found"]
    assert round(snap["prob"]["HOU"], 2) == 0.74  # the post-kickoff 0.20 is ignored
    assert round(snap["move"]["HOU"] * 100) == 8
    assert snap["trades_counted"] == 3  # the post-kickoff $1.2M trade is ignored
    whales = snap["whales"]
    assert len(whales) == 1 and whales[0]["label"] == "whale bet" and whales[0]["usd"] == 5_600_000
    assert whales[0]["team"] == "HOU" and whales[0]["source_url"] == "https://polygonscan.com/tx/0xtx1"
    # Selling Texans counts as money on the Eagles.
    assert snap["flow"]["PHI"]["trades"] == 2
    assert [b["usd"] for b in snap["big_trades"]] == [5_600_000, 15_000]


def test_live_snapshot_includes_everything():

    snap = pm.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, cutoff=KICKOFF.replace(hour=23, day=25), get=fake_get)
    assert snap["trades_counted"] == 4 and snap["flow_complete"]
    assert {w["label"] for w in snap["whales"]} == {"whale bet", "big bet"}


def test_no_market_and_errors_are_reported_not_raised():
    snap = pm.game_snapshot("NE", "KC", "2026-12-21", KICKOFF, get=lambda u, p: None)
    assert snap["found"] is False and "No Polymarket market" in snap["note"]

    def boom(u, p):
        raise pm.PolymarketError("could not reach Polymarket")

    assert "could not reach" in pm.game_snapshot("NE", "KC", "2026-12-21", KICKOFF, get=boom)["error"]


def test_team_mapping():
    assert pm.team_for("Kansas City Chiefs", ("NE", "KC")) == "KC"
    assert pm.team_for("Patriots", ("NE", "KC")) == "NE"
    assert pm.team_for("Over", ("NE", "KC")) is None


def test_trades_outside_the_window_are_not_counted():
    old = dict(TRADES[0], timestamp=T0 - 5 * 86400)

    def get(url, params):
        if url.endswith("/v2/trades"):
            return {"data": [TRADES[1], old], "pagination": {"next_cursor": "more"}}
        return fake_get(url, params)

    snap = pm.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, cutoff=KICKOFF, get=get)
    assert snap["trades_counted"] == 1 and snap["flow_complete"] and snap["whales"] == []
