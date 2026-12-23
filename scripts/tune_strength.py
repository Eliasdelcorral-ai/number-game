"""Tune Elo and schedule spots on early seasons, check them on later ones, and measure what Elo
adds on top of the betting market. Writes reports/strength_tuning.md.

  python scripts/tune_strength.py
"""

from __future__ import annotations

import itertools
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import history  # noqa: E402
from app.ratings import Elo, EloSettings, log_loss  # noqa: E402

NFL_TUNE, NFL_CHECK, NFL_TEST = (2006, 2017), (2018, 2023), (2024, 2026)
NBA_TUNE, NBA_TEST = (2024, 2025), (2026, 2026)


def logit(p: float) -> float:
    p = min(max(p, 1e-4), 1 - 1e-4)
    return math.log(p / (1 - p))


def in_range(g, rng) -> bool:
    return rng[0] <= g.season <= rng[1]


def score(games, s: EloSettings, rng, skip_first_days: int = 0):
    """Log loss and accuracy of Elo over the seasons in rng (all games still update ratings)."""
    pairs, hits, n = [], 0, 0
    starts: dict[int, object] = {}
    for g, p in Elo(s).run(games):
        if not in_range(g, rng) or g.winner is None:
            continue
        first = starts.setdefault(g.season, g.day)
        if (g.day - first).days < skip_first_days:
            continue
        won = g.winner == g.away
        pairs.append((p, won))
        hits += (p > 0.5) == won
        n += 1
    return log_loss(pairs), hits / n, n


def fit_logistic(xs: list[list[float]], ys: list[int], iters: int = 30) -> list[float]:
    """Plain Newton's-method logistic regression (no numpy needed)."""
    k = len(xs[0])
    w = [0.0] * k
    for _ in range(iters):
        grad = [0.0] * k
        hess = [[0.0] * k for _ in range(k)]
        for x, y in zip(xs, ys):
            z = sum(wi * xi for wi, xi in zip(w, x))
            p = 1 / (1 + math.exp(-z))
            for i in range(k):
                grad[i] += (y - p) * x[i]
                for j in range(k):
                    hess[i][j] -= p * (1 - p) * x[i] * x[j]
        # solve hess * step = grad (Gaussian elimination)
        a = [row[:] + [grad[i]] for i, row in enumerate(hess)]
        for c in range(k):
            piv = max(range(c, k), key=lambda r: abs(a[r][c]))
            a[c], a[piv] = a[piv], a[c]
            for r in range(k):
                if r != c and a[c][c]:
                    f = a[r][c] / a[c][c]
                    a[r] = [ar - f * ac for ar, ac in zip(a[r], a[c])]
        step = [a[i][k] / a[i][i] for i in range(k)]
        w = [wi - si for wi, si in zip(w, step)]
    return w


def main() -> None:
    lines = ["# Strength tuning", "", "Elo and schedule spots are tuned on early seasons only, then checked on later ones.", ""]

    # ---------------- NFL ----------------
    nfl = history.nfl_games(1999)
    best = None
    for k, home, carry in itertools.product((10, 15, 20, 25, 30), (20, 35, 48, 60), (0.5, 0.67, 0.8)):
        ll, acc, n = score(nfl, EloSettings(k, home, carry), NFL_TUNE)
        if best is None or ll < best[0]:
            best = (ll, EloSettings(k, home, carry))
    base = best[1]
    best_rest = min(
        ((score(nfl, EloSettings(base.k, base.home, base.carry, rest_pts=r), NFL_TUNE)[0], r) for r in (0, 3, 6, 10, 15)),
    )
    nfl_s = EloSettings(base.k, base.home, base.carry, rest_pts=best_rest[1])
    lines += ["## NFL", "", f"Best on {NFL_TUNE[0]}-{NFL_TUNE[1]}: K {nfl_s.k}, home edge {nfl_s.home}, "
              f"season carry-over {nfl_s.carry}, rest {nfl_s.rest_pts} points a day.", "",
              "| Seasons | Games | Elo log loss | Elo accuracy | Elo without rest | Market accuracy | Market log loss |", "|---|---|---|---|---|---|---|"]
    for rng in (NFL_TUNE, NFL_CHECK, NFL_TEST):
        ll, acc, n = score(nfl, nfl_s, rng)
        ll0, acc0, _ = score(nfl, EloSettings(nfl_s.k, nfl_s.home, nfl_s.carry), rng)
        mk = [(g.away_prob, g.winner == g.away) for g in nfl if in_range(g, rng) and g.away_prob is not None and g.winner]
        macc = sum((p > 0.5) == w for p, w in mk) / len(mk)
        lines.append(f"| {rng[0]}-{rng[1]} | {n} | {ll:.4f} | {acc:.1%} | {acc0:.1%} | {macc:.1%} | {log_loss(mk):.4f} |")

    # What does Elo add on top of the market? Fit on the check seasons, test on the test seasons.
    elo_p = {g.game_id: p for g, p in Elo(nfl_s).run(nfl)}
    rows = [(g, elo_p[g.game_id]) for g in nfl if g.away_prob is not None and g.winner]
    fit_rows = [(g, p) for g, p in rows if in_range(g, NFL_CHECK)]
    w = fit_logistic([[logit(g.away_prob), logit(p), 1.0] for g, p in fit_rows], [int(g.winner == g.away) for g, _ in fit_rows])
    share = w[1] / (w[0] + w[1]) if (w[0] + w[1]) else 0
    test_rows = [(g, p) for g, p in rows if in_range(g, NFL_TEST)]

    def blend_acc(alpha: float):
        pairs = []
        for g, p in test_rows:
            z = (1 - alpha) * logit(g.away_prob) + alpha * logit(p)
            pairs.append((1 / (1 + math.exp(-z)), g.winner == g.away))
        return sum((q > 0.5) == won for q, won in pairs) / len(pairs), log_loss(pairs)

    lines += ["", f"Market + Elo, fitted on {NFL_CHECK[0]}-{NFL_CHECK[1]}: market weight {w[0]:.2f}, Elo weight {w[1]:.2f} "
              f"(Elo's share {share:.0%}).", "", f"On {NFL_TEST[0]}-{NFL_TEST[1]}:", "", "| Elo share | Accuracy | Log loss |", "|---|---|---|"]
    for alpha in sorted({0.0, 0.1, 0.25, round(max(0.0, min(1.0, share)), 2), 0.5, 1.0}):
        acc, ll = blend_acc(alpha)
        lines.append(f"| {alpha:.0%} | {acc:.1%} | {ll:.4f} |")

    # ---------------- NBA ----------------
    nba = history.nba_games()
    best = None
    for k, home, carry in itertools.product((6, 8, 10, 15, 20), (20, 35, 50, 75, 100), (0.3, 0.4, 0.5, 0.75)):
        ll, _, _ = score(nba, EloSettings(k, home, carry), NBA_TUNE, skip_first_days=21)
        if best is None or ll < best[0]:
            best = (ll, EloSettings(k, home, carry))
    base = best[1]
    best_sp = min(
        (score(nba, EloSettings(base.k, base.home, base.carry, rest_pts=r, b2b_pts=b), NBA_TUNE, 21)[0], r, b)
        for r in (0, 5, 10, 20) for b in (0, 15, 30, 45, 60)
    )
    nba_s = EloSettings(base.k, base.home, base.carry, rest_pts=best_sp[1], b2b_pts=best_sp[2])
    lines += ["", "## NBA", "", f"Best on the {NBA_TUNE[0]} and {NBA_TUNE[1]} seasons: K {nba_s.k}, home edge {nba_s.home}, "
              f"season carry-over {nba_s.carry}, rest {nba_s.rest_pts} points a day, back-to-back {nba_s.b2b_pts} points.", "",
              "| Season | Games | Elo log loss | Elo accuracy | Elo without schedule spots |", "|---|---|---|---|---|"]
    for rng in ((2024, 2024), (2025, 2025), NBA_TEST):
        ll, acc, n = score(nba, nba_s, rng, 21)
        _, acc0, _ = score(nba, EloSettings(nba_s.k, nba_s.home, nba_s.carry), rng, 21)
        lines.append(f"| {rng[0]} | {n} | {ll:.4f} | {acc:.1%} | {acc0:.1%} |")
    b2b = [g for g in nba if in_range(g, NBA_TUNE) and g.winner and (g.away_rest == 1) != (g.home_rest == 1)]
    tired_lost = sum((g.winner == g.home) if g.away_rest == 1 else (g.winner == g.away) for g in b2b)
    lines += ["", f"Games where only one team was on a back-to-back ({NBA_TUNE[0]}-{NBA_TUNE[1]}): {len(b2b)}; "
              f"the tired team lost {tired_lost / len(b2b):.1%}."]
    lines += ["", "## Settings to use", "", "```", f'"nfl": {nfl_s!r},', f'"nba": {nba_s!r},', "```", ""]
    out = ROOT / "reports" / "strength_tuning.md"
    out.write_text("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
