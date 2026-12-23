from app.config import DEFAULT_WEIGHTS
from app.scoring import TeamInputs, bet_class, score_game


def _pair(**kw):
    away = TeamInputs(team="NE", **kw.get("away", {}))
    home = TeamInputs(team="KC", **kw.get("home", {}))
    return away, home


def test_scores_add_to_100_and_respect_weights():
    away, home = _pair(away={"numerology_raw": 4, "win_prob": 0.2}, home={"numerology_raw": 0, "win_prob": 0.8})
    r = score_game(away, home, DEFAULT_WEIGHTS, favorite="KC")
    assert round(r.scores["NE"]["total"] + r.scores["KC"]["total"], 1) == 100.0
    for part, w in DEFAULT_WEIGHTS.items():
        assert round(r.scores["NE"][part] + r.scores["KC"][part], 1) == w


def test_always_names_a_winner_and_labels_low_confidence():
    away, home = _pair(away={"win_prob": 0.52}, home={"win_prob": 0.48})
    r = score_game(away, home, DEFAULT_WEIGHTS, favorite="NE")
    assert r.winner in ("NE", "KC")
    assert r.low_confidence  # gap is about 1 point
    assert not r.tiebreak


def test_exact_tie_goes_to_betting_favorite():
    away, home = _pair()
    r = score_game(away, home, DEFAULT_WEIGHTS, favorite="NE")
    assert r.tiebreak and r.low_confidence
    assert r.winner == "NE"
    r2 = score_game(away, home, DEFAULT_WEIGHTS, favorite=None)
    assert r2.winner == "KC"  # no favourite: home team


def test_clear_gap_is_not_low_confidence():
    away, home = _pair(away={"numerology_raw": 9, "win_prob": 0.7}, home={"numerology_raw": 0, "win_prob": 0.3})
    r = score_game(away, home, DEFAULT_WEIGHTS, favorite="NE")
    assert r.winner == "NE" and not r.low_confidence and r.gap >= 5


def test_custom_weights():
    away, home = _pair(away={"numerology_raw": 5}, home={"numerology_raw": 0})
    r = score_game(away, home, {"numerology": 100, "money": 0, "strength": 0}, favorite=None)
    assert r.scores["NE"]["money"] == 0 and r.scores["NE"]["strength"] == 0
    assert r.scores["NE"]["total"] > 80


def test_money_signals_move_the_money_part():
    away, home = _pair(
        away={"money_pct": 70, "ticket_pct": 40, "bets": [{"amount_usd": 5_000_000, "label": "whale bet"}]},
        home={"money_pct": 30, "ticket_pct": 60},
    )
    r = score_game(away, home, DEFAULT_WEIGHTS, favorite=None)
    assert r.scores["NE"]["money"] > r.scores["KC"]["money"]


def test_bet_thresholds():
    assert bet_class(5_000_000) == "whale bet"
    assert bet_class(12_500_000) == "whale bet"
    assert bet_class(4_999_999) == "big bet"
    assert bet_class(1_000_000) == "big bet"
    assert bet_class(999_999) is None


def test_follows_a_clear_favorite_even_when_the_score_leans_the_other_way():
    from app.scoring import TeamInputs, score_game

    away = TeamInputs(team="A", numerology_raw=9, numerology_lines=[], win_prob=0.30)
    home = TeamInputs(team="H", numerology_raw=0, numerology_lines=[], win_prob=0.70)
    w = {"numerology": 100, "money": 0, "strength": 0}
    assert score_game(away, home, w, "H").winner == "A"
    r = score_game(away, home, w, "H", 0.55)
    assert r.winner == "H" and r.followed_favorite and r.low_confidence
    # A near coin flip is left to the score.
    away.win_prob, home.win_prob = 0.48, 0.52
    assert score_game(away, home, w, "H", 0.55).winner == "A"
