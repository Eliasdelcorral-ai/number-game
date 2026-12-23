"""Pick Score. Deterministic: same inputs, same pick.

Each part (numerology, money, strength) has a weight (default 40/30/30). For each part the two
teams split that weight by their share of the signal, so each team's score is out of 100 and the
two scores add up to 100. The higher score is the pick. Every game gets a named winner:
  * gap under 5 points  -> labelled "low confidence"
  * exact tie           -> the betting favourite (home team if there is no favourite)
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from .config import BIG_BET_USD, LOW_CONFIDENCE_GAP, WHALE_BET_USD


@dataclass
class TeamInputs:
    team: str
    numerology_raw: int = 0
    numerology_lines: list[str] = field(default_factory=list)
    win_prob: Optional[float] = None  # de-vigged moneyline probability
    form: list[str] = field(default_factory=list)  # last 5, "W"/"L"/"T"
    injury_load: float = 0.0
    injury_notes: list[str] = field(default_factory=list)
    money_pct: Optional[float] = None  # share of money on this team's side (0-100)
    ticket_pct: Optional[float] = None  # share of tickets on this team's side (0-100)
    money_source: str = ""  # where the split came from, e.g. "Polymarket trades"
    line_move: Optional[float] = None  # change in implied win probability since the first snapshot
    bets: list[dict] = field(default_factory=list)  # reported single wagers on this team
    elo_prob: Optional[float] = None  # Elo win chance before the game (app/ratings.py)
    elo_rating: Optional[int] = None
    spot_notes: list[str] = field(default_factory=list)  # schedule spots: rest, back-to-backs


@dataclass
class PickResult:
    winner: str
    loser: str
    scores: dict[str, dict[str, float]]
    low_confidence: bool
    tiebreak: bool
    reasons: list[str]
    part_notes: dict[str, dict[str, list[str]]]
    followed_favorite: bool = False

    @property
    def gap(self) -> float:
        return round(self.scores[self.winner]["total"] - self.scores[self.loser]["total"], 1)


def bet_class(amount_usd: float) -> Optional[str]:
    if amount_usd >= WHALE_BET_USD:
        return "whale bet"
    if amount_usd >= BIG_BET_USD:
        return "big bet"
    return None


def _share(a: float, b: float) -> float:
    """a's share of a+b with +1 smoothing, so 0 vs 0 is an even split."""
    return (a + 1) / (a + b + 2)


def _clamp(x: float, lo: float = 0.05, hi: float = 0.95) -> float:
    return max(lo, min(hi, x))


def _avg(parts: list[float]) -> float:
    return sum(parts) / len(parts) if parts else 0.5


def score_game(
    away: TeamInputs,
    home: TeamInputs,
    weights: dict[str, int],
    favorite: Optional[str],
    follow_favorite_at: float = 0.0,
) -> PickResult:
    notes: dict[str, dict[str, list[str]]] = {t.team: {"numerology": [], "money": [], "strength": []} for t in (away, home)}

    # --- Numerology --------------------------------------------------------
    num_away = _share(away.numerology_raw, home.numerology_raw)
    for t in (away, home):
        notes[t.team]["numerology"] = [f"Numerology points: {t.numerology_raw}"] + t.numerology_lines

    # --- Strength ------------------------------------------------------------
    strength_parts: list[tuple[float, float]] = []  # (weight, away share)
    if away.win_prob is not None and home.win_prob is not None:
        strength_parts.append((0.7, away.win_prob))
        for t in (away, home):
            notes[t.team]["strength"].append(f"Market win probability {t.win_prob:.0%}")
    form_w = {t.team: t.form.count("W") for t in (away, home)}
    if away.elo_prob is not None and home.elo_prob is not None:
        # Elo replaces last-5 form: in replays it called winners better (reports/strength_tuning.md).
        strength_parts.append((0.2, away.elo_prob))
        for t in (away, home):
            notes[t.team]["strength"].append(f"Elo rating {t.elo_rating}: {t.elo_prob:.0%} win chance")
            notes[t.team]["strength"] += t.spot_notes
            notes[t.team]["strength"].append(f"Last {len(t.form)}: {'-'.join(t.form) or 'no games'} (shown, not counted)")
    elif away.form or home.form:
        strength_parts.append((0.2, _share(form_w[away.team], form_w[home.team])))
        for t in (away, home):
            notes[t.team]["strength"].append(f"Last {len(t.form)}: {'-'.join(t.form) or 'no games'} ({form_w[t.team]} wins)")
    strength_parts.append((0.1, _share(home.injury_load, away.injury_load)))
    for t in (away, home):
        notes[t.team]["strength"].append(
            f"Injury report load {t.injury_load:g}" + (f": {', '.join(t.injury_notes)}" if t.injury_notes else "")
        )
    total_w = sum(w for w, _ in strength_parts)
    str_away = sum(w * s for w, s in strength_parts) / total_w

    # --- Money ---------------------------------------------------------------
    # In the whale test (reports/whale_test.md) only the overall money share beat the market price;
    # big single trades, money-vs-tickets and line moves did not, so they are shown but not counted.
    money_parts: list[float] = []
    if away.money_pct is not None and away.ticket_pct is not None:
        money_parts.append(_clamp(away.money_pct / 100))
        for t in (away, home):
            notes[t.team]["money"].append(
                f"{t.money_pct:.0f}% of the money ({t.ticket_pct:.0f}% of tickets)"
                + (f" · {t.money_source}" if t.money_source else "")
            )
    if away.line_move is not None and abs(away.line_move) >= 0.005:
        for t in (away, home):
            notes[t.team]["money"].append(f"Line moved {t.line_move * 100:+.1f} pts of win probability (shown, not counted)")
    for t in (away, home):
        for b in t.bets:
            notes[t.team]["money"].append(
                f"{b['label'].capitalize()}: ${b['amount_usd']:,.0f} ({b.get('sportsbook') or 'book not named'}; shown, not counted)"
            )
    if not money_parts:
        for t in (away, home):
            notes[t.team]["money"].append("No money signals available, so this part is split evenly")
    money_away = _avg(money_parts)

    # --- Totals --------------------------------------------------------------
    shares = {"numerology": num_away, "money": money_away, "strength": str_away}
    scores: dict[str, dict[str, float]] = {away.team: {}, home.team: {}}
    for part, s in shares.items():
        w = weights.get(part, 0)
        scores[away.team][part] = round(w * s, 1)
        scores[home.team][part] = round(w * (1 - s), 1)
    for team in scores:
        scores[team]["total"] = round(sum(scores[team][p] for p in shares), 1)

    a_total, h_total = scores[away.team]["total"], scores[home.team]["total"]
    tiebreak = abs(a_total - h_total) < 0.05
    if tiebreak:
        winner = favorite if favorite in (away.team, home.team) else home.team
    else:
        winner = away.team if a_total > h_total else home.team
    gap = abs(a_total - h_total)
    low = gap < LOW_CONFIDENCE_GAP
    fav_prob = {away.team: away.win_prob, home.team: home.win_prob}.get(favorite) if favorite else None
    followed = False
    if follow_favorite_at and fav_prob is not None and fav_prob >= follow_favorite_at and winner != favorite:
        # The market is fairly sure: the pick follows it, and says the score disagreed.
        winner, followed, low = favorite, True, True
    loser = home.team if winner == away.team else away.team

    reasons = []
    for part in ("numerology", "money", "strength"):
        diff = scores[winner][part] - scores[loser][part]
        if abs(diff) >= 0.05:
            reasons.append(f"{part.capitalize()} {'favours' if diff > 0 else 'goes against'} {winner} by {abs(diff):.1f}")
    if followed:
        reasons.insert(0, f"The markets give {winner} a {fav_prob:.0%} win chance, so the pick follows the favorite. "
                          f"The Pick Score leaned {loser}, so this is low confidence")
    elif tiebreak:
        why = "betting favourite" if favorite == winner else "home team (no betting favourite)"
        reasons.insert(0, f"Scores tied, so the pick goes to the {why}")
    elif low:
        reasons.insert(0, f"Low confidence: the scores are only {gap:.1f} points apart")

    return PickResult(
        winner=winner,
        loser=loser,
        scores=scores,
        low_confidence=low,
        tiebreak=tiebreak,
        followed_favorite=followed,
        reasons=reasons,
        part_notes=notes,
    )
