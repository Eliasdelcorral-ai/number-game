"""Fixed numerology rules. Pure functions, no LLM, no randomness.

These rules are versioned. A pick records RULES_VERSION when it is made, and the rules
are never changed to fit a result. Any change to this file that alters an output must
bump RULES_VERSION.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date

RULES_VERSION = "1.0"

MASTER_NUMBERS = (11, 22, 33)

MEANINGS = {
    1: "leadership, new beginnings",
    2: "partnership, balance",
    3: "creativity, expression",
    4: "structure, discipline",
    5: "change, freedom",
    6: "harmony, responsibility",
    7: "introspection, analysis",
    8: "power, ambition",
    9: "completion, endings",
    11: "intuition (master number)",
    22: "master builder (master number)",
    33: "master teacher (master number)",
}


@dataclass(frozen=True)
class Reduction:
    original: int
    value: int
    steps: tuple[str, ...]

    @property
    def is_master(self) -> bool:
        return self.value in MASTER_NUMBERS

    @property
    def meaning(self) -> str:
        return MEANINGS.get(self.value, "")

    def explain(self) -> str:
        """'73 → 7+3=10 → 1+0=1' style text."""
        if not self.steps:
            return f"{self.original} is already a single number"
        return f"{self.original} → " + " → ".join(self.steps)


def digit_sum(n: int) -> int:
    return sum(int(d) for d in str(abs(n)))


def reduce_number(n: int) -> Reduction:
    """Add digits until one digit remains, keeping master numbers 11, 22 and 33."""
    if n < 0:
        raise ValueError("numerology works on non-negative whole numbers")
    steps: list[str] = []
    current = n
    while current > 9 and current not in MASTER_NUMBERS:
        digits = [int(d) for d in str(current)]
        nxt = sum(digits)
        steps.append(f"{'+'.join(map(str, digits))}={nxt}")
        current = nxt
    return Reduction(original=n, value=current, steps=tuple(steps))


def reduce_digits(text: str) -> Reduction:
    """Reduce all digits found in a string (e.g. a date or a 10-4 record)."""
    digits = "".join(c for c in text if c.isdigit())
    if not digits:
        raise ValueError(f"no digits in {text!r}")
    # Adding the digits of the joined string is the same as adding every digit in the text.
    return reduce_number(int(digits))


def date_number(d: date) -> Reduction:
    """Date number: all digits of the full date (M/D/YYYY) added and reduced."""
    return reduce_digits(f"{d.month}{d.day}{d.year}")


def record_number(wins: int, losses: int, ties: int = 0) -> Reduction:
    return reduce_digits(f"{wins}{losses}{ties if ties else ''}")


# ---------------------------------------------------------------------------
# Team numerology score (rules v1.0)
# ---------------------------------------------------------------------------

POINTS_JERSEY_MATCH = 3      # a key player's jersey reduces to the date number
POINTS_MASTER_JERSEY = 1     # a key player's jersey reduces to 11, 22 or 33
POINTS_RECORD_MATCH = 3      # season record reduces to the date number
POINTS_WIN_STREAK_MATCH = 2  # winning streak length reduces to the date number
POINTS_LOSS_STREAK_MATCH = 1 # losing streak length reduces to the date number
POINTS_TEAM_NUMBER_MATCH = 2 # sum of all the team's numbers reduces to the date number


@dataclass
class TeamNumbers:
    team: str
    jerseys: list[tuple[str, int]] = field(default_factory=list)  # (player name, jersey number)
    wins: int = 0
    losses: int = 0
    ties: int = 0
    streak: int = 0  # +3 = won last 3, -2 = lost last 2, 0 = none


@dataclass
class NumerologyResult:
    team: str
    raw: int
    lines: list[str]


def score_team(numbers: TeamNumbers, game_date: date) -> NumerologyResult:
    """Score one team's resonance with the game's date number. Fixed point table."""
    dn = date_number(game_date)
    raw = 0
    lines: list[str] = []
    for name, jersey in numbers.jerseys:
        r = reduce_number(jersey)
        if r.value == dn.value:
            raw += POINTS_JERSEY_MATCH
            lines.append(f"{name} wears No. {jersey} ({r.explain()}), matching the date number {dn.value} (+{POINTS_JERSEY_MATCH})")
        if r.is_master:
            raw += POINTS_MASTER_JERSEY
            lines.append(f"{name}'s No. {jersey} reduces to master number {r.value} (+{POINTS_MASTER_JERSEY})")
    if numbers.wins or numbers.losses or numbers.ties:
        rec = record_number(numbers.wins, numbers.losses, numbers.ties)
        if rec.value == dn.value:
            raw += POINTS_RECORD_MATCH
            lines.append(f"Record {fmt_record(numbers)} reduces to {rec.value}, matching the date number (+{POINTS_RECORD_MATCH})")
    if numbers.streak:
        s = reduce_number(abs(numbers.streak))
        if s.value == dn.value:
            pts = POINTS_WIN_STREAK_MATCH if numbers.streak > 0 else POINTS_LOSS_STREAK_MATCH
            kind = "winning" if numbers.streak > 0 else "losing"
            raw += pts
            lines.append(f"{abs(numbers.streak)}-game {kind} streak matches the date number (+{pts})")
    total = sum(j for _, j in numbers.jerseys) + numbers.wins + numbers.losses + abs(numbers.streak)
    if total:
        tn = reduce_number(total)
        if tn.value == dn.value:
            raw += POINTS_TEAM_NUMBER_MATCH
            lines.append(f"Team number {total} ({tn.explain()}) matches the date number (+{POINTS_TEAM_NUMBER_MATCH})")
    if not lines:
        lines.append(f"No numbers line up with the date number {dn.value}")
    return NumerologyResult(team=numbers.team, raw=raw, lines=lines)


def fmt_record(n: TeamNumbers) -> str:
    return f"{n.wins}-{n.losses}" + (f"-{n.ties}" if n.ties else "")


def number_bullet(n: int) -> str:
    """The closing numerology bullet in the house style."""
    r = reduce_number(n)
    if not r.steps:
        return f"Numerology: {n} is a {'master' if r.is_master else 'root'} number ({r.meaning})."
    digits = [int(d) for d in str(n)]
    seen: set[int] = set()
    named = []
    for d in digits:
        named.append(f"{d}" if d in seen else f"{d} ({MEANINGS[d].split(',')[0]})" if d in MEANINGS else f"{d}")
        seen.add(d)
    if 0 in digits or len(digits) > 3:
        lead, verb = str(n), "reduces"
    else:
        lead, verb = ", ".join(named[:-1]) + " and " + named[-1], "reduce"
    return f"Numerology: {lead} {verb} to {', then '.join(r.steps)} ({r.meaning.split(',')[0]})."
