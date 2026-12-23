"""Building, locking and grading picks."""

from __future__ import annotations

import json
import logging
from dataclasses import asdict
from datetime import date, datetime, timedelta, timezone
from typing import Any, Optional

from sqlmodel import Session, select

from .agent.research import money_inputs
from .config import DISCLAIMER, PICK_TIERS, settings
from .db import Analysis, Game, Pick, get_weights, latest_analysis, utcnow
from .numerology import RULES_VERSION, date_number, record_number, reduce_number, score_team, zodiac
from .scoring import PickResult, TeamInputs, score_game
from .sources import markets, odds_api
from .sports.base import adapter, team_name

log = logging.getLogger(__name__)


PM_FULL_WEIGHT_USD = 25_000  # Polymarket money flow counts fully once this much has been traded


class PickClosed(RuntimeError):
    """Raised when someone tries to create or change a pick after kickoff."""


def _aware(dt: datetime) -> datetime:
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def money_payload_as_of(session: Session, game: Game, as_of: Optional[datetime]) -> Optional[dict]:
    q = select(Analysis).where(Analysis.kind == "money", Analysis.key == game.id)
    if as_of is not None:
        q = q.where(Analysis.created_at <= as_of)
    row = session.exec(q.order_by(Analysis.created_at.desc())).first()
    return row.payload if row else None


def market_payload_as_of(session: Session, game: Game, kind: str, as_of: Optional[datetime]) -> Optional[dict]:
    """Latest prediction-market snapshot ("polymarket" or "kalshi"). For a backtest (as_of set)
    only a snapshot cut off at or before as_of counts."""
    rows = session.exec(
        select(Analysis).where(Analysis.kind == kind, Analysis.key == game.id).order_by(Analysis.created_at.desc())
    ).all()
    for row in rows:
        p = row.payload
        if as_of is None:
            return p
        if p.get("cutoff") and datetime.fromisoformat(p["cutoff"]) <= _aware(as_of):
            return p
    return None


def polymarket_payload_as_of(session: Session, game: Game, as_of: Optional[datetime]) -> Optional[dict]:
    return market_payload_as_of(session, game, "polymarket", as_of)


def analyze_game(session: Session, game: Game, *, as_of: Optional[datetime] = None, use_money: bool = True) -> dict[str, Any]:
    """Everything the game page and the pick need, using only information from before `as_of`."""
    weights = get_weights(session)
    gdate = date.fromisoformat(game.local_date)
    dn = date_number(gdate)

    sport = adapter(game.sport)
    ctxs = {side: sport.team_context(game, side) for side in ("away", "home")}
    num = {side: score_team(ctxs[side].numbers(), gdate) for side in ctxs}
    # Rules 1.1 (name numbers, life paths, Chinese zodiac) are worked out alongside but not counted
    # until a replay shows whether they help. They are stored so the replay can compare.
    num_next = {side: score_team(ctxs[side].numbers(), gdate, "1.1") for side in ctxs}
    lines = odds_api.line_view(session, game, as_of)
    money_payload = money_payload_as_of(session, game, as_of) if use_money else None
    money = money_inputs(money_payload, game.away, game.home)
    pm = market_payload_as_of(session, game, "polymarket", as_of) or {}
    ks = market_payload_as_of(session, game, "kalshi", as_of) or {}
    mk = markets.combine({"Polymarket": pm, "Kalshi": ks}, game.away, game.home)
    mk_ok = mk["found"]
    mk_name = " + ".join(mk["sources"])

    # Market probability: prediction markets first, then The Odds API / schedule line.
    if mk_ok and mk.get("prob"):
        win_prob, favorite, prob_source = mk["prob"], max(mk["prob"], key=mk["prob"].get), mk_name
        if mk["prob"][game.away] == mk["prob"][game.home]:
            favorite = None
    elif lines.get("available"):
        win_prob, favorite, prob_source = lines["prob"], lines.get("favorite"), lines["source_label"]
    else:
        win_prob, favorite, prob_source = None, None, ""
    if mk_ok and mk.get("move"):
        move = mk["move"]
    elif lines.get("available") and lines["snapshots"] > 1:
        move = lines["move"]
    else:
        move = None
    # Money share: a verified published split first, otherwise Polymarket's trade flow.
    split, split_source = money["split"], "published splits"
    if not split and mk_ok and mk.get("flow"):
        f = mk["flow"]
        # Small markets are noisy: below $25,000 traded, pull the split toward 50/50 in proportion.
        w = min(1.0, (mk.get("cash_total") or 0) / PM_FULL_WEIGHT_USD)
        split = {t: (50 + (f[t]["money_pct"] - 50) * w, 50 + (f[t]["ticket_pct"] - 50) * w) for t in (game.away, game.home)}
        split_source = f"{mk_name}, {mk.get('trades_counted', 0):,} trades, ${mk.get('cash_total', 0):,.0f}"
        if w < 1:
            split_source += f", small market so counted at {w:.0%}"
    bets = {t: list(money["bets"][t]) for t in (game.away, game.home)}
    for w in mk.get("whales", []) if mk_ok else []:
        bets[w["team"]].append({"amount_usd": w["usd"], "label": w["label"], "sportsbook": w.get("source", "Polymarket"), "source_url": w["source_url"]})

    elo_row = latest_analysis(session, "elo", game.sport)
    elo = (elo_row.payload if elo_row else {}).get(game.id)
    inputs = {}
    for side, ctx in ctxs.items():
        t = ctx.team
        inputs[side] = TeamInputs(
            team=t,
            numerology_raw=num[side].raw,
            numerology_lines=num[side].lines,
            win_prob=win_prob[t] if win_prob else None,
            form=ctx.last5,
            injury_load=sport.injury_load(ctx),
            injury_notes=[f"{i.name} ({i.position}) {i.status}" for i in ctx.injuries if i.key_player or i.status == "Out"][:6],
            money_pct=split[t][0] if split else None,
            ticket_pct=split[t][1] if split else None,
            money_source=split_source if split else "",
            line_move=move[t] if move else None,
            bets=bets[t],
            elo_prob=(elo["p"] if side == "away" else 1 - elo["p"]) if elo else None,
            elo_rating=elo[side] if elo else None,
            spot_notes=[x for x in (elo or {}).get("spots", []) if x.startswith(t + " ")],
        )
    result = score_game(inputs["away"], inputs["home"], weights, favorite, settings.follow_favorite_at)

    matchup = {}
    for side, ctx in ctxs.items():
        matchup[ctx.team] = {
            "name": team_name(ctx.team, game.sport),
            "side": side,
            "record": ctx.record,
            "record_number": record_number(ctx.wins, ctx.losses, ctx.ties).explain()
            if (ctx.wins or ctx.losses or ctx.ties)
            else "no games yet",
            "streak": ctx.streak_text,
            "last5": ctx.last5,
            "key_players": [
                {**asdict(p), "reduction": reduce_number(p.jersey).explain() if p.jersey is not None else ""}
                for p in ctx.key_players
            ],
            "injuries": [asdict(i) for i in ctx.injuries],
        }

    return {
        "game_id": game.id,
        "weights": weights,
        "rules_version": RULES_VERSION,
        "follow_favorite_at": settings.follow_favorite_at,
        "elo": elo,
        "numerology_next": {
            ctxs[side].team: {"raw": num_next[side].raw, "lines": [l for l in num_next[side].lines if l not in num[side].lines]}
            for side in ctxs
        },
        "zodiac": "{} {}".format(*zodiac(gdate)),
        "as_of": (as_of or utcnow()).isoformat(),
        "date_number": {"date": game.local_date, "value": dn.value, "explain": dn.explain(), "meaning": dn.meaning},
        "matchup": matchup,
        "lines": _lines_summary(lines),
        "money": {
            "payload_found": money_payload is not None,
            "split": money["split"],
            "bets": money["bets"],
            "used": use_money,
        },
        "polymarket": pm,
        "kalshi": ks,
        "markets": mk,
        "prob_source": prob_source,
        "result": {
            "winner": result.winner,
            "loser": result.loser,
            "scores": result.scores,
            "low_confidence": result.low_confidence,
            "tiebreak": result.tiebreak,
            "followed_favorite": result.followed_favorite,
            "gap": result.gap,
            "reasons": result.reasons,
            "part_notes": result.part_notes,
        },
        "favorite": favorite,
        "sources": sport.SOURCE_PAGES,
        "sport": game.sport,
        "disclaimer": DISCLAIMER,
    }


def _lines_summary(lines: dict[str, Any]) -> dict[str, Any]:
    if not lines.get("available"):
        return {"available": False}
    o, c = lines["opening"], lines["current"]
    return {
        "available": True,
        "source": lines["source_label"],
        "snapshots": lines["snapshots"],
        "opening": {"away_ml": o.away_ml, "home_ml": o.home_ml, "home_spread": o.home_spread, "taken_at": _iso(o.taken_at)},
        "current": {"away_ml": c.away_ml, "home_ml": c.home_ml, "home_spread": c.home_spread, "total": c.total, "taken_at": _iso(c.taken_at)},
        "prob": lines["prob"],
        "move": lines["move"],
        "favorite": lines["favorite"],
    }


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() if dt else None


def get_pick(session: Session, game_id: str) -> Optional[Pick]:
    return session.exec(select(Pick).where(Pick.game_id == game_id)).first()


def upsert_pick(
    session: Session, game: Game, *, now: Optional[datetime] = None, backtest: bool = False
) -> Pick:
    """Create or refresh the (unlocked) pick for a game. Locked picks never change."""
    now = _aware(now or utcnow())
    kickoff = _aware(game.kickoff)
    pick = get_pick(session, game.id)
    if pick and pick.locked:
        return pick
    if backtest:
        as_of = kickoff - timedelta(minutes=settings.lock_minutes_before)
    else:
        if now >= kickoff:
            raise PickClosed(f"{game.id} has started; picks are closed")
        as_of = now
    analysis = analyze_game(session, game, as_of=as_of if backtest else None, use_money=not backtest)
    if backtest:
        analysis["money"]["note"] = (
            "Backtest: news reports of splits and bets are not used, because pages read today could include "
            "information from after kickoff. Polymarket and Kalshi trades and prices are used only up to the lock time."
        )
    r = analysis["result"]
    pick = pick or Pick(game_id=game.id, sport=game.sport, kickoff=kickoff, winner="", loser="", winner_score=0, loser_score=0)
    pick.backtest = backtest
    pick.kickoff = kickoff
    pick.winner, pick.loser = r["winner"], r["loser"]
    pick.winner_score = r["scores"][r["winner"]]["total"]
    pick.loser_score = r["scores"][r["loser"]]["total"]
    pick.low_confidence, pick.tiebreak = r["low_confidence"], r["tiebreak"]
    pick.favorite = analysis["favorite"]
    pick.rules_version = RULES_VERSION
    pick.detail_json = json.dumps(analysis, default=str)
    pick.updated_at = now
    session.add(pick)
    session.commit()
    session.refresh(pick)
    return pick


def lock_pick(session: Session, game: Game, *, now: Optional[datetime] = None, backtest: bool = False) -> Pick:
    now = _aware(now or utcnow())
    pick = upsert_pick(session, game, now=now, backtest=backtest)
    if not pick.locked:
        pick.locked_at = (_aware(game.kickoff) - timedelta(minutes=settings.lock_minutes_before)) if backtest else now
        session.add(pick)
        session.commit()
        session.refresh(pick)
    return pick


def due_for_lock(session: Session, now: Optional[datetime] = None) -> list[Game]:
    now = _aware(now or utcnow())
    window_end = now + timedelta(minutes=settings.lock_minutes_before)
    games = session.exec(select(Game).where(Game.kickoff > now, Game.kickoff <= window_end)).all()
    return [g for g in games if not ((p := get_pick(session, g.id)) and p.locked)]


def grade_picks(session: Session) -> int:
    n = 0
    for pick in session.exec(select(Pick).where(Pick.locked_at.is_not(None), Pick.result.is_(None))).all():
        game = session.get(Game, pick.game_id)
        if not game or not game.is_final:
            continue
        scores = {game.home: game.home_score, game.away: game.away_score}
        pick.result = _grade(scores, pick.winner, pick.loser)
        if pick.favorite:
            other = game.home if pick.favorite == game.away else game.away
            pick.favorite_result = _grade(scores, pick.favorite, other)
        pick.graded_at = utcnow()
        session.add(pick)
        n += 1
    session.commit()
    return n


def _grade(scores: dict[str, int], team: str, other: str) -> str:
    if scores[team] > scores[other]:
        return "W"
    if scores[team] < scores[other]:
        return "L"
    return "P"


def pick_price(detail: dict, team: Optional[str]) -> Optional[float]:
    """The market's win chance for `team` when the pick locked (prediction markets, else the line)."""
    if not team:
        return None
    mk = detail.get("markets") or {}
    if mk.get("found") and (mk.get("prob") or {}).get(team):
        return mk["prob"][team]
    lines = detail.get("lines") or {}
    return (lines.get("prob") or {}).get(team)


def pick_tier(pick: Any) -> Optional[dict[str, Any]]:
    """"Very strong" / "Strong" label for a pick, from the market's win chance for the picked team
    when the pick was made, with that tier's tested win rate. None below the lowest tier."""
    if not pick or not getattr(pick, "winner", None):
        return None
    price = pick_price(pick.detail or {}, pick.winner)
    if price is None:
        return None
    for t in PICK_TIERS:
        if price >= t["min_prob"]:
            return {**t, "price": price, "rate": t["won"] / t["games"]}
    return None


def pretend_value(result: Optional[str], price: Optional[float]) -> float:
    """A pretend $100 at fair odds: a win at a 60% price pays $66.67; a loss costs $100; a push or no price is $0."""
    if result not in ("W", "L") or not price or not (0 < price < 1):
        return 0.0
    return 100 * (1 / price - 1) if result == "W" else -100.0


def record_summary(session: Session, *, backtest: bool = False) -> dict[str, Any]:
    picks = session.exec(select(Pick).where(Pick.backtest == backtest, Pick.result.is_not(None))).all()

    def tally(rows: list[Pick], attr: str = "result") -> dict[str, Any]:
        w = sum(1 for p in rows if getattr(p, attr) == "W")
        l = sum(1 for p in rows if getattr(p, attr) == "L")
        pu = sum(1 for p in rows if getattr(p, attr) == "P")
        return {"w": w, "l": l, "p": pu, "rate": (w / (w + l)) if (w + l) else None}

    by_sport: dict[str, Any] = {}
    for sport in sorted({p.sport for p in picks}):
        rows = [p for p in picks if p.sport == sport]
        with_fav = [p for p in rows if p.favorite_result]
        by_sport[sport] = {
            "picks": tally(rows),
            "normal": tally([p for p in rows if not p.low_confidence]),
            "low": tally([p for p in rows if p.low_confidence]),
            "favorite": tally(with_fav, "favorite_result"),
        }
    def value(rows: list[Pick]) -> dict[str, float]:
        mine = fav = 0.0
        for p in rows:
            d = p.detail
            mine += pretend_value(p.result, pick_price(d, p.winner))
            if p.favorite:
                fav += pretend_value(p.favorite_result, pick_price(d, p.favorite))
        return {"mine": round(mine), "favorite": round(fav)}

    for sport, t in by_sport.items():
        t["value"] = value([p for p in picks if p.sport == sport])
    tiers = []
    for t in PICK_TIERS:
        rows = [p for p in picks if (pt := pick_tier(p)) and pt["key"] == t["key"]]
        tiers.append({**t, "tested": t["won"] / t["games"], "live": tally(rows)})
    return {
        "overall": tally(list(picks)),
        "favorite": tally([p for p in picks if p.favorite_result], "favorite_result"),
        "value": value(list(picks)),
        "tiers": tiers,
        "by_sport": by_sport,
        "count": len(picks),
    }


def latest_patterns(session: Session, game_id: str) -> Optional[Analysis]:
    return latest_analysis(session, "patterns", game_id)
