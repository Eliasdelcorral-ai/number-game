from app.sources.odds_api import _consensus, american_to_prob, devig, prob_to_american


def test_odds_conversions():
    assert round(american_to_prob(-200), 4) == 0.6667
    assert round(american_to_prob(150), 2) == 0.4
    assert prob_to_american(0.6667) == -200
    a, h = devig(463, -630)
    assert abs(a + h - 1) < 1e-9 and h > 0.8


def test_consensus_takes_median_across_books():
    event = {"home_team": "Kansas City Chiefs", "away_team": "New England Patriots", "bookmakers": [
        {"markets": [
            {"key": "h2h", "outcomes": [{"name": "Kansas City Chiefs", "price": -600}, {"name": "New England Patriots", "price": 450}]},
            {"key": "spreads", "outcomes": [{"name": "Kansas City Chiefs", "price": -110, "point": -10.5}, {"name": "New England Patriots", "price": -110, "point": 10.5}]},
            {"key": "totals", "outcomes": [{"name": "Over", "price": -110, "point": 44.5}, {"name": "Under", "price": -110, "point": 44.5}]},
        ]},
        {"markets": [{"key": "h2h", "outcomes": [{"name": "Kansas City Chiefs", "price": -650}, {"name": "New England Patriots", "price": 480}]}]},
        {"markets": [{"key": "h2h", "outcomes": [{"name": "Kansas City Chiefs", "price": -620}, {"name": "New England Patriots", "price": 460}]}]},
    ]}
    c = _consensus(event)
    assert c["books"] == 3 and c["home_ml"] == -620 and c["away_ml"] == 460
    assert c["home_spread"] == -10.5 and c["total"] == 44.5
