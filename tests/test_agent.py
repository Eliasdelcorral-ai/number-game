"""The agent loop against a scripted fake client: no network, no API key."""

from types import SimpleNamespace as NS

from app.agent import research

PAGE = "Harry Clarke carried eight times for 73 yards as Chicago won the 1940 title game 73-0 over Washington."


def blk(d):
    """A content block that behaves like the SDK's (attribute access + to_dict())."""
    obj = NS(**d)
    obj.to_dict = lambda: d
    return obj


def resp(blocks, stop):
    return NS(
        content=[blk(b) for b in blocks],
        stop_reason=stop,
        usage=NS(input_tokens=10, output_tokens=5, cache_read_input_tokens=0, server_tool_use=NS(web_search_requests=1)),
        container=None,
        model="claude-sonnet-5-6",
    )


class FakeClient:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.beta = NS(messages=NS(create=self.create))

    def create(self, **kwargs):
        self.calls.append(kwargs)
        return self.script.pop(0)


def test_claims_are_verified_against_fetched_pages():
    fetch = {"type": "web_fetch_tool_result", "tool_use_id": "f1", "content": {
        "type": "web_fetch_result", "url": "https://www.pro-football-reference.com/boxscores/194012080chi.htm",
        "content": {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": PAGE}}}}
    good = {"type": "tool_use", "id": "t1", "name": "record_claim", "input": {
        "text": "73 rushing yards inside the 73-0 game: Harry Clarke ran for 73 yards on 8 carries.",
        "category": "player stat", "source_url": "https://www.pro-football-reference.com/boxscores/194012080chi.htm",
        "quote": "Harry Clarke carried eight times for 73 yards", "featured_number": 73}}
    made_up = {"type": "tool_use", "id": "t2", "name": "record_claim", "input": {
        "text": "73 scoreless ties: 73 games in pro football history ended 0-0.",
        "category": "history", "source_url": "https://www.pro-football-reference.com/boxscores/194012080chi.htm",
        "quote": "73 games in pro football history ended 0-0", "featured_number": 73}}
    client = FakeClient([
        resp([{"type": "server_tool_use", "id": "f1", "name": "web_fetch", "input": {}}, fetch, good, made_up], "tool_use"),
        resp([{"type": "text", "text": "Recorded 2 claims.", "citations": None}], "end_turn"),
    ])
    out = research.find_patterns("73", sport="NFL", fetcher=lambda u: None, client=client)

    by_text = {c["text"].split(":")[0]: c for c in out["claims"]}
    assert by_text["73 rushing yards inside the 73-0 game"]["status"] == "verified"
    assert by_text["73 scoreless ties"]["status"] == "unverified"
    assert out["numerology"] == ["Numerology: 7 (introspection) and 3 (creativity) reduce to 7+3=10, then 1+0=1 (leadership)."]

    # Tool results went back in one user message, and the unverified one told Claude so.
    msgs = client.calls[1]["messages"]  # the loop's message list (shared, so it also holds the final turn)
    results = msgs[2]["content"]
    assert msgs[2]["role"] == "user"
    assert [r["tool_use_id"] for r in results] == ["t1", "t2"]
    assert "UNVERIFIED" in results[1]["content"]
    # Request shape: adaptive thinking, web tools, strict client tool, server-side fallback.
    call = client.calls[0]
    assert call["model"] == "claude-sonnet-5-6"
    assert call["thinking"] == {"type": "adaptive"}
    names = [t.get("name") for t in call["tools"]]
    assert names[:2] == ["web_search", "web_fetch"] and "record_claim" in names
    assert all(t.get("strict") for t in call["tools"] if "input_schema" in t)
    assert call["fallbacks"] == "default"


def test_money_bets_are_classified_and_only_verified_ones_count():
    page = "A bettor placed a $5.5 million wager on the Chiefs moneyline at Caesars Sportsbook on Sunday morning."
    fetch = {"type": "web_fetch_tool_result", "tool_use_id": "f1", "content": {
        "type": "web_fetch_result", "url": "https://news.example.com/whale",
        "content": {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": page}}}}
    bet = {"type": "tool_use", "id": "b1", "name": "record_bet", "input": {
        "team": "KC", "amount_usd": 5_500_000, "sportsbook": "Caesars", "wager": "Chiefs ML", "reported_date": "2026-12-21",
        "source_url": "https://news.example.com/whale", "quote": "placed a $5.5 million wager on the Chiefs moneyline at Caesars"}}
    rumour = {"type": "tool_use", "id": "b2", "name": "record_bet", "input": {
        "team": "NE", "amount_usd": 2_000_000, "sportsbook": "", "wager": "Patriots +10.5", "reported_date": "",
        "source_url": "https://news.example.com/whale", "quote": "a $2 million bet on the Patriots"}}
    client = FakeClient([
        resp([fetch, bet, rumour], "tool_use"),
        resp([{"type": "text", "text": "No public splits found.", "citations": None}], "end_turn"),
    ])
    from datetime import datetime, timezone

    out = research.find_money(away="NE", home="KC", away_name="New England Patriots", home_name="Kansas City Chiefs",
                              kickoff=datetime(2026, 12, 22, 1, 15, tzinfo=timezone.utc), fetcher=lambda u: None, client=client)
    assert [b["label"] for b in out["bets"]] == ["whale bet", "big bet"]
    assert [b["status"] for b in out["bets"]] == ["verified", "unverified"]
    used = research.money_inputs(out, "NE", "KC")
    assert len(used["bets"]["KC"]) == 1 and used["bets"]["NE"] == [] and used["split"] is None


def test_refusal_and_pause_turn_are_handled():
    client = FakeClient([
        resp([{"type": "server_tool_use", "id": "s", "name": "web_search", "input": {}}], "pause_turn"),
        resp([{"type": "text", "text": "", "citations": None}], "refusal"),
    ])
    client.script[1].stop_details = None
    out = research.find_patterns("73", fetcher=lambda u: None, client=client)
    assert len(client.calls) == 2  # resumed after pause_turn without adding a user message
    assert [m["role"] for m in client.calls[1]["messages"]][1:] == ["assistant", "assistant"]
    assert "declined" in out["error"] and out["claims"] == []
