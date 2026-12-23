"""Test each numerology rule on its own across NFL 2006-2026. Writes reports/numerology_lab.md.

The rule list below was fixed before any result was looked at. A rule "favors" a team when that
team meets it and the opponent doesn't. For each rule we count how often the favored team won,
and compare that with the betting market's own win chance for the same team, so a rule that just
happens to pick favorites gets no credit.

A rule is kept only if:
  1. on 2006-2017 its favored team won more than half the time, with p < 0.05 after the Holm
     correction for testing many rules at once, and
  2. on 2018-2026 its favored team still won more than half the time and beat the market's
     expected rate.

  python scripts/numerology_lab.py
"""

from __future__ import annotations

import math
import sys
from collections import defaultdict
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import history  # noqa: E402
from app.numerology import (  # noqa: E402
    date_number, life_path, name_number, record_number, reduce_number, zodiac, zodiac_harmony,
)

TUNE, CHECK = (2006, 2017), (2018, 2026)

# Team names as they were at the time (the game id keeps the original team code).
NAMES = {
    "ARI": "Arizona Cardinals", "ATL": "Atlanta Falcons", "BAL": "Baltimore Ravens", "BUF": "Buffalo Bills",
    "CAR": "Carolina Panthers", "CHI": "Chicago Bears", "CIN": "Cincinnati Bengals", "CLE": "Cleveland Browns",
    "DAL": "Dallas Cowboys", "DEN": "Denver Broncos", "DET": "Detroit Lions", "GB": "Green Bay Packers",
    "HOU": "Houston Texans", "IND": "Indianapolis Colts", "JAX": "Jacksonville Jaguars", "KC": "Kansas City Chiefs",
    "LA": "Los Angeles Rams", "LAC": "Los Angeles Chargers", "LV": "Las Vegas Raiders", "MIA": "Miami Dolphins",
    "MIN": "Minnesota Vikings", "NE": "New England Patriots", "NO": "New Orleans Saints", "NYG": "New York Giants",
    "NYJ": "New York Jets", "OAK": "Oakland Raiders", "PHI": "Philadelphia Eagles", "PIT": "Pittsburgh Steelers",
    "SD": "San Diego Chargers", "SEA": "Seattle Seahawks", "SF": "San Francisco 49ers", "STL": "St. Louis Rams",
    "TB": "Tampa Bay Buccaneers", "TEN": "Tennessee Titans",
}


def team_name(code: str, season: int) -> str:
    if code == "WAS":
        return "Washington Redskins" if season <= 2019 else "Washington Football Team" if season <= 2021 else "Washington Commanders"
    return NAMES[code]


# Each rule: (key, description, test(team_facts, game_facts) -> bool)
Facts = dict
RULES: list[tuple[str, str, Callable[[Facts, Facts], bool]]] = [
    ("jersey", "QB jersey reduces to the date number", lambda t, g: t["jersey"] is not None and t["jersey"] == g["dn"]),
    ("master_jersey", "QB jersey reduces to 11, 22 or 33", lambda t, g: t["jersey_master"]),
    ("record", "Record before the game reduces to the date number", lambda t, g: t["record"] == g["dn"]),
    ("win_streak", "Win streak length reduces to the date number", lambda t, g: t["streak"] > 0 and t["streak_n"] == g["dn"]),
    ("loss_streak", "Loss streak length reduces to the date number", lambda t, g: t["streak"] < 0 and t["streak_n"] == g["dn"]),
    ("team_number", "Team number (QB jersey + wins + losses + streak) reduces to the date number", lambda t, g: t["team_number"] == g["dn"]),
    ("name", "Team name number equals the date number", lambda t, g: t["name"] == g["dn"]),
    ("life_path", "QB life path equals the date number", lambda t, g: t["life_path"] == g["dn"]),
    ("master_life_path", "QB life path is 11, 22 or 33", lambda t, g: t["life_path"] in (11, 22, 33)),
    ("zodiac", "QB's birth animal is in harmony with the year's animal", lambda t, g: t["animal"] is not None and zodiac_harmony(t["animal"], g["animal"])),
]


def binom_p_greater(k: int, n: int) -> float:
    """One-sided P(X >= k) for X ~ Binomial(n, 0.5), normal approximation with continuity correction."""
    if n == 0:
        return 1.0
    z = (k - 0.5 - n / 2) / math.sqrt(n / 4)
    return 0.5 * math.erfc(z / math.sqrt(2))


def build() -> list[tuple[history.HGame, dict, dict]]:
    games = history.nfl_games(2006, with_qbs=True)
    results: dict[tuple[str, int], list[str]] = defaultdict(list)
    out = []
    for g in games:
        dn = date_number(g.day).value
        gf = {"dn": dn, "animal": zodiac(g.day)[1]}
        codes = g.game_id.split("_")[2:4]  # original away, home codes
        facts = {}
        for team, code in ((g.away, codes[0]), (g.home, codes[1])):
            res = results[(team, g.season)]
            w, l, t = res.count("W"), res.count("L"), res.count("T")
            streak = 0
            if res and res[-1] != "T":
                for r in reversed(res):
                    if r != res[-1]:
                        break
                    streak += 1
                streak = streak if res[-1] == "W" else -streak
            qb = g.qb.get(team) or {}
            jersey = qb.get("jersey", -1)
            jr = reduce_number(jersey) if jersey is not None and jersey >= 0 else None
            birth = qb.get("birth")
            facts[team] = {
                "jersey": jr.value if jr else None,
                "jersey_master": bool(jr and jr.is_master),
                "record": record_number(w, l, t).value if (w or l or t) else None,
                "streak": streak,
                "streak_n": reduce_number(abs(streak)).value if streak else None,
                "team_number": reduce_number(max(jersey, 0) + w + l + abs(streak)).value if (jersey >= 0 or w or l) else None,
                "name": name_number(team_name(code, g.season)).value,
                "life_path": life_path(birth).value if birth else None,
                "animal": zodiac(birth)[1] if birth else None,
            }
        out.append((g, gf, facts))
        if g.winner:
            results[(g.winner, g.season)].append("W")
            results[(g.home if g.winner == g.away else g.away, g.season)].append("L")
        else:
            results[(g.away, g.season)].append("T")
            results[(g.home, g.season)].append("T")
    return out


def evaluate(rows, test, rng):
    n = k = 0
    market_exp = 0.0
    with_mk = 0
    for g, gf, facts in rows:
        if not (rng[0] <= g.season <= rng[1]) or not g.winner:
            continue
        a, h = test(facts[g.away], gf), test(facts[g.home], gf)
        if a == h:
            continue
        team = g.away if a else g.home
        n += 1
        k += g.winner == team
        if g.away_prob is not None:
            market_exp += g.away_prob if team == g.away else 1 - g.away_prob
            with_mk += 1
    return n, k, (market_exp / with_mk if with_mk else None)


def main() -> None:
    rows = build()
    table = []
    for key, desc, test in RULES:
        n1, k1, m1 = evaluate(rows, test, TUNE)
        n2, k2, m2 = evaluate(rows, test, CHECK)
        table.append({"key": key, "desc": desc, "n1": n1, "k1": k1, "m1": m1, "p1": binom_p_greater(k1, n1),
                      "n2": n2, "k2": k2, "m2": m2})
    # Holm correction on the tune-period p-values.
    order = sorted(range(len(table)), key=lambda i: table[i]["p1"])
    m = len(table)
    running = 0.0
    for rank, i in enumerate(order):
        running = max(running, min(1.0, (m - rank) * table[i]["p1"]))
        table[i]["p1_holm"] = running
    for r in table:
        r["kept"] = (r["n1"] and r["k1"] / r["n1"] > 0.5 and r["p1_holm"] < 0.05 and r["n2"]
                     and r["k2"] / r["n2"] > 0.5 and (r["m2"] is None or r["k2"] / r["n2"] > r["m2"]))

    def pct(k, n):
        return f"{100 * k / n:.1f}%" if n else "–"

    lines = ["# Numerology rule lab (NFL 2006-2026)", "",
             "Each rule tested on its own. \"Won\" is how often the team the rule favored won; \"market\" is the betting "
             "market's average win chance for that same team, so a rule that only follows favorites gets no credit.", "",
             f"| Rule | {TUNE[0]}-{TUNE[1]} games | won | market | p (Holm) | {CHECK[0]}-{CHECK[1]} games | won | market | Kept |",
             "|---|---|---|---|---|---|---|---|---|"]
    for r in table:
        lines.append(f"| {r['desc']} | {r['n1']} | {pct(r['k1'], r['n1'])} | {pct(r['m1'] or 0, 1)} | {r['p1_holm']:.2f} | "
                     f"{r['n2']} | {pct(r['k2'], r['n2'])} | {pct(r['m2'] or 0, 1)} | {'yes' if r['kept'] else 'no'} |")
    kept = [r["key"] for r in table if r["kept"]]
    lines += ["", f"Kept: {', '.join(kept) if kept else 'none'}.", "",
              "Notes: QB only (rosters give each season's QB jersey and birth date). Records and streaks count games of the "
              "same season before this one. Team names are the names used that season.", ""]
    (ROOT / "reports" / "numerology_lab.md").write_text("\n".join(lines))
    print("\n".join(lines))


if __name__ == "__main__":
    main()
