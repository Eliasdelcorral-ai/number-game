"""Kalshi client, the trade book and the combined market view, against sample responses shaped
like the public API (no network)."""

from datetime import datetime, timezone

from app.sources import kalshi
from app.sources.markets import TradeBook, combine

KICKOFF = datetime(2026, 12, 25, 1, 15, tzinfo=timezone.utc)
CUTOFF = datetime(2026, 12, 25, 1, 0, tzinfo=timezone.utc)
T0 = int(datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp())


def iso(ts: int) -> str:
    return datetime.fromtimestamp(ts, timezone.utc).isoformat().replace("+00:00", "Z")


EVENT = {
    "event": {"event_ticker": "KXNFLGAME-26DEC24HOUPHI", "title": "Houston vs Philadelphia"},
    "markets": [
        {"ticker": "KXNFLGAME-26DEC24HOUPHI-HOU", "last_price_dollars": "0.7500", "volume_fp": "1000", "open_time": "2026-12-10T00:00:00Z"},
        {"ticker": "KXNFLGAME-26DEC24HOUPHI-PHI", "last_price_dollars": "0.2500", "volume_fp": "500", "open_time": "2026-12-10T00:00:00Z"},
    ],
}

TRADES = {
    "KXNFLGAME-26DEC24HOUPHI-HOU": [
        # taker bought HOU yes: $7M on HOU -> whale
        {"trade_id": "a", "count_fp": "10000000", "yes_price_dollars": "0.7000", "no_price_dollars": "0.3000", "taker_side": "yes",
         "created_time": iso(T0 + 100), "ticker": "KXNFLGAME-26DEC24HOUPHI-HOU"},
        # taker bought HOU no: money on PHI at the no price
        {"trade_id": "b", "count_fp": "1000", "yes_price_dollars": "0.7200", "no_price_dollars": "0.2800", "taker_side": "no",
         "created_time": iso(T0 + 200), "ticker": "KXNFLGAME-26DEC24HOUPHI-HOU"},
    ],
    "KXNFLGAME-26DEC24HOUPHI-PHI": [
        {"trade_id": "c", "count_fp": "40000", "yes_price_dollars": "0.2600", "no_price_dollars": "0.7400", "taker_side": "yes",
         "created_time": iso(T0 + 300), "ticker": "KXNFLGAME-26DEC24HOUPHI-PHI", "is_block_trade": True},
    ],
}


def fake_get(url, params):
    if url.endswith("/events/KXNFLGAME-26DEC24HOUPHI"):
        return EVENT
    if "/events/" in url:
        return None
    if url.endswith("/markets/trades"):
        rows = [t for t in TRADES[params["ticker"]]
                if params["min_ts"] <= kalshi._ts(t) <= params["max_ts"]]
        return {"trades": sorted(rows, key=kalshi._ts, reverse=True), "cursor": ""}
    if url.endswith("/candlesticks"):
        team = url.split("/")[-2].rsplit("-", 1)[-1]
        close = {"HOU": "0.6000", "PHI": "0.4000"}[team]
        return {"candlesticks": [{"end_period_ts": T0 - 86400, "price": {"close_dollars": None}},
                                 {"end_period_ts": T0, "price": {"close_dollars": close}}]}
    raise AssertionError(url)


def test_event_tickers_use_local_date_and_kalshi_codes():
    t = kalshi.event_tickers("JAX", "LA", "2026-12-24", KICKOFF)
    assert t[0] == "KXNFLGAME-26DEC24JACLAR"
    assert "KXNFLGAME-26DEC25JACLAR" in t


def test_snapshot_money_flow_whales_and_prices():
    snap = kalshi.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, cutoff=CUTOFF, get=fake_get)
    assert snap["found"] and snap["title"] == "Houston vs Philadelphia"
    f = snap["flow"]
    assert snap["trades_counted"] == 3
    assert round(f["HOU"]["usd"]) == 7_000_000
    assert round(f["PHI"]["usd"]) == 280 + 10_400  # "no" on HOU at 28c + "yes" on PHI at 26c
    assert [w["label"] for w in snap["whales"]] == ["whale bet"]
    assert snap["whales"][0]["trader"] == "anonymous" and "min_ts=" in snap["whales"][0]["source_url"]
    block = next(b for b in snap["big_trades"] if b["team"] == "PHI")
    assert block["block_trade"]
    # last trade on each market: HOU 0.72, PHI 0.26 -> normalized; opened at 0.60 / 0.40
    assert abs(snap["prob"]["HOU"] - 0.72 / 0.98) < 1e-9
    assert abs(snap["move"]["HOU"] - (0.72 / 0.98 - 0.60)) < 1e-9


def test_live_cache_only_adds_new_trades():
    shift = int(datetime.now(timezone.utc).timestamp()) - 3600 - T0  # move the sample trades to the last hour
    calls = []

    def live_get(url, params):
        if url.endswith("/markets/trades"):
            calls.append(params["min_ts"])
            rows = [dict(t, created_time=iso(kalshi._ts(t) + shift)) for t in TRADES[params["ticker"]]]
            rows = [t for t in rows if params["min_ts"] <= kalshi._ts(t) <= params["max_ts"]]
            return {"trades": rows, "cursor": ""}
        return fake_get(url, params)

    cache: dict = {}
    s1 = kalshi.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, get=live_get, cache=cache)
    s2 = kalshi.game_snapshot("HOU", "PHI", "2026-12-24", KICKOFF, get=live_get, cache=cache)
    assert s1["trades_counted"] == s2["trades_counted"] == 3  # refetched overlap isn't double-counted
    assert calls[2] > calls[0]  # the second refresh only asks for trades after the newest one seen


def test_trade_book_dedupes_and_windows():
    b = TradeBook()
    v = {"id": "x", "timestamp": 1000, "team": "HOU", "usd": 20_000.0, "label": ""}
    b.add(v)
    b.add(dict(v))
    assert b.summary(0, 2000, "HOU", "PHI")["trades_counted"] == 1
    assert b.summary(0, 2000, "HOU", "PHI")["big_trades"][0]["id"] == "x"
    b.prune(5000)
    assert b.summary(5000, 6000, "HOU", "PHI")["trades_counted"] == 0


def test_combine_adds_flow_and_weights_prices_by_dollars():
    pm = {"found": True, "prob": {"HOU": 0.80, "PHI": 0.20}, "cash_total": 1_000,
          "flow": {"HOU": {"usd": 900, "trades": 1}, "PHI": {"usd": 100, "trades": 3}},
          "big_trades": [], "whales": [], "latest_trades": [{"timestamp": 5, "usd": 200}]}
    ks = {"found": True, "prob": {"HOU": 0.70, "PHI": 0.30}, "cash_total": 9_000,
          "flow": {"HOU": {"usd": 4_000, "trades": 6}, "PHI": {"usd": 5_000, "trades": 10}},
          "big_trades": [{"usd": 50_000, "timestamp": 1, "team": "PHI", "label": ""}], "whales": [],
          "latest_trades": [{"timestamp": 9, "usd": 150}]}
    mk = combine({"Polymarket": pm, "Kalshi": ks}, "HOU", "PHI")
    assert mk["sources"] == ["Polymarket", "Kalshi"]
    assert abs(mk["prob"]["HOU"] - 0.71) < 1e-9
    assert mk["flow"]["HOU"]["usd"] == 4_900 and mk["trades_counted"] == 20
    assert mk["big_trades"][0]["source"] == "Kalshi"
    assert [t["timestamp"] for t in mk["latest_trades"]] == [9, 5]
    assert combine({"Polymarket": {"found": False}, "Kalshi": None}, "HOU", "PHI") == {"found": False, "sources": []}
