from app.agent.verify import UNVERIFIED, VERIFIED, Evidence, Verifier, normalize

PAGE = "The Chicago Bears beat Washington 73\u20130 in the 1940 NFL Championship Game, the most lopsided result in league history."


def _evidence():
    ev = Evidence()
    ev.add_blocks([
        {"type": "web_fetch_tool_result", "tool_use_id": "x", "content": {
            "type": "web_fetch_result", "url": "https://www.example.com/1940/",
            "content": {"type": "document", "source": {"type": "text", "media_type": "text/plain", "data": PAGE}}}},
        {"type": "web_search_tool_result", "tool_use_id": "y", "content": [
            {"type": "web_search_result", "url": "https://other.example.org/a", "title": "t", "encrypted_content": "zzz"}]},
        {"type": "text", "text": "x", "citations": [
            {"type": "web_search_result_location", "url": "https://cite.example.org/b", "cited_text": "Clarke ran for 73 yards on 8 carries", "encrypted_index": "q"}]},
    ])
    return ev


def no_fetch(url):
    return None


def test_quote_in_fetched_page_is_verified():
    v = Verifier(_evidence(), fetcher=no_fetch)
    status, _ = v.check("http://example.com/1940", "Chicago Bears beat Washington 73-0 in the 1940 NFL Championship Game")
    assert status == VERIFIED


def test_quote_in_citation_is_verified():
    v = Verifier(_evidence(), fetcher=no_fetch)
    assert v.check("https://cite.example.org/b", "Clarke ran for 73 yards on 8 carries")[0] == VERIFIED


def test_invented_quote_is_unverified():
    v = Verifier(_evidence(), fetcher=no_fetch)
    assert v.check("https://www.example.com/1940/", "The Bears scored 74 points")[0] == UNVERIFIED


def test_quote_from_an_unfetched_url_is_unverified():
    v = Verifier(_evidence(), fetcher=no_fetch)
    # Search results only carry encrypted snippets, so there is nothing to match.
    status, note = v.check("https://other.example.org/a", "Chicago Bears beat Washington 73-0")
    assert status == UNVERIFIED and "could not be checked" in note


def test_missing_source_is_unverified():
    v = Verifier(_evidence(), fetcher=no_fetch)
    assert v.check("", "anything at all here")[0] == UNVERIFIED


def test_server_side_fetch_fallback():
    v = Verifier(Evidence(), fetcher=lambda url: "<p>Miami knelt with 33 seconds left, leading 70&ndash;20.</p>")
    assert v.check("https://x.example/dolphins", "Miami knelt with 33 seconds left, leading 70-20")[0] == VERIFIED


def test_normalize_handles_dashes_commas_and_case():
    assert normalize("A $1,500,000 Bet \u2014 on KC") == "a $1500000 bet - on kc"
