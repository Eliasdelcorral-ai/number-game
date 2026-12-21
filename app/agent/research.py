"""The two research jobs the agent does: finding number patterns and finding money signals."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import Any, Optional

from ..numerology import number_bullet
from ..scoring import bet_class
from .client import ClientTool, run_agent
from .prompts import MONEY_SYSTEM, PATTERN_SYSTEM
from .verify import VERIFIED, Evidence, PageFetcher, Verifier, http_fetch

log = logging.getLogger(__name__)

CATEGORIES = ["score", "margin", "player stat", "jersey", "history", "scorigami", "date", "streak", "record", "other"]


def _source_fields() -> dict[str, Any]:
    return {
        "source_url": {"type": "string", "description": "URL of the page you fetched that states this."},
        "quote": {"type": "string", "description": "10-40 words copied exactly from that page, containing the key numbers."},
    }


def _label(text: str) -> str:
    return text.split(":", 1)[0].strip().lower()


class _Recorder:
    def __init__(self, fetcher: Optional[PageFetcher]):
        self.evidence = Evidence()
        self.verifier = Verifier(self.evidence, fetcher)

    def on_blocks(self, blocks: list[dict[str, Any]]) -> None:
        self.evidence.add_blocks(blocks)

    def check(self, url: str, quote: str) -> tuple[str, str]:
        return self.verifier.check(url, quote)


def _reply(status: str, note: str) -> str:
    if status == VERIFIED:
        return f"Recorded as verified ({note})."
    return (
        f"Recorded as UNVERIFIED ({note}). If the page does state this, record it again with a quote "
        "copied exactly; otherwise leave it."
    )


# ---------------------------------------------------------------------------
# Patterns
# ---------------------------------------------------------------------------


def find_patterns(
    subject: str,
    *,
    sport: str = "NFL",
    context: str = "",
    cutoff: Optional[datetime] = None,
    max_claims: int = 8,
    fetcher: Optional[PageFetcher] = http_fetch,
    client=None,
) -> dict[str, Any]:
    rec = _Recorder(fetcher)
    claims: list[dict[str, Any]] = []

    def record_claim(inp: dict[str, Any]) -> str:
        text = inp["text"].strip()
        if not inp.get("source_url"):
            return "Not recorded: every claim needs a source_url."
        status, note = rec.check(inp["source_url"], inp["quote"])
        claim = {
            "text": text,
            "category": inp["category"],
            "source_url": inp["source_url"],
            "quote": inp["quote"],
            "featured_number": inp.get("featured_number") or 0,
            "status": status,
            "note": note,
        }
        # A corrected re-submission replaces the earlier unverified version of the same pattern.
        for i, old in enumerate(claims):
            if _label(old["text"]) == _label(text):
                if old["status"] == VERIFIED and status != VERIFIED:
                    return "Already recorded as verified; keeping the verified version."
                claims[i] = claim
                return _reply(status, note)
        if len([c for c in claims if c["status"] == VERIFIED]) >= max_claims:
            return f"You already have {max_claims} verified claims. Stop now."
        claims.append(claim)
        return _reply(status, note)

    tool = ClientTool(
        name="record_claim",
        description=(
            "Record one number pattern you confirmed on a page you fetched. One fact per call. "
            "The app checks the quote against the page."
        ),
        input_schema={
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "'Label: one factual sentence', in the house style."},
                "category": {"type": "string", "enum": CATEGORIES},
                **_source_fields(),
                "featured_number": {"type": "integer", "description": "The main number in this pattern, or 0."},
            },
            "required": ["text", "category", "source_url", "quote", "featured_number"],
            "additionalProperties": False,
        },
        handler=record_claim,
    )

    now = datetime.now(timezone.utc)
    lines = [f"Subject: {subject}", f"Sport: {sport}", f"Current time (UTC): {now:%Y-%m-%d %H:%M}"]
    if cutoff:
        lines.append(f"Cutoff: use only facts from before {cutoff:%Y-%m-%d %H:%M} UTC.")
    if context:
        lines.append(f"Context:\n{context}")
    lines.append(f"Find up to {max_claims} patterns and record each with record_claim.")
    run = run_agent(PATTERN_SYSTEM, "\n".join(lines), [tool], on_blocks=rec.on_blocks, client=client)

    numbers = _featured_numbers(subject, claims)
    return {
        "subject": subject,
        "sport": sport,
        "claims": claims,
        "numerology": [number_bullet(n) for n in numbers],
        "summary": run.final_text,
        "error": run.error,
        "usage": run.usage,
        "model": run.model,
        "generated_at": now.isoformat(),
    }


def _featured_numbers(subject: str, claims: list[dict[str, Any]]) -> list[int]:
    s = subject.strip()
    if re.fullmatch(r"\d{1,6}", s):
        return [int(s)]
    counts: dict[int, int] = {}
    for c in claims:
        n = c.get("featured_number") or 0
        if c["status"] == VERIFIED and n > 0:
            counts[n] = counts.get(n, 0) + 1
    return [n for n, _ in sorted(counts.items(), key=lambda kv: -kv[1])[:2]]


# ---------------------------------------------------------------------------
# Money signals
# ---------------------------------------------------------------------------


def find_money(
    *,
    away: str,
    home: str,
    away_name: str,
    home_name: str,
    kickoff: datetime,
    cutoff: Optional[datetime] = None,
    fetcher: Optional[PageFetcher] = http_fetch,
    client=None,
) -> dict[str, Any]:
    rec = _Recorder(fetcher)
    splits: list[dict[str, Any]] = []
    bets: list[dict[str, Any]] = []
    teams = [away, home]

    def record_splits(inp: dict[str, Any]) -> str:
        for k in ("ticket_pct", "money_pct"):
            if not 0 <= inp[k] <= 100:
                return f"Not recorded: {k} must be between 0 and 100."
        status, note = rec.check(inp["source_url"], inp["quote"])
        splits.append({**inp, "status": status, "note": note})
        return _reply(status, note)

    def record_bet(inp: dict[str, Any]) -> str:
        if inp["amount_usd"] <= 0:
            return "Not recorded: amount_usd must be positive."
        status, note = rec.check(inp["source_url"], inp["quote"])
        label = bet_class(inp["amount_usd"]) or "reported bet under $1 million"
        bets.append({**inp, "label": label, "status": status, "note": note})
        return _reply(status, note)

    team_enum = {"type": "string", "enum": teams, "description": f"{away} = {away_name}, {home} = {home_name}"}
    tools = [
        ClientTool(
            name="record_splits",
            description="Record public betting splits for one side of this game, from a page you fetched.",
            input_schema={
                "type": "object",
                "properties": {
                    "team": team_enum,
                    "market": {"type": "string", "enum": ["moneyline", "spread"]},
                    "ticket_pct": {"type": "number", "description": "Percent of bets on this team."},
                    "money_pct": {"type": "number", "description": "Percent of money (handle) on this team."},
                    "as_of": {"type": "string", "description": "Date/time the source gives for these numbers, or ''."},
                    **_source_fields(),
                },
                "required": ["team", "market", "ticket_pct", "money_pct", "as_of", "source_url", "quote"],
                "additionalProperties": False,
            },
            handler=record_splits,
        ),
        ClientTool(
            name="record_bet",
            description="Record one reported single wager on this game, from a page you fetched.",
            input_schema={
                "type": "object",
                "properties": {
                    "team": team_enum,
                    "amount_usd": {"type": "number", "description": "Stake in US dollars."},
                    "sportsbook": {"type": "string", "description": "Sportsbook named in the report, or ''."},
                    "wager": {"type": "string", "description": "What the bet was, e.g. 'Chiefs -10.5'."},
                    "reported_date": {"type": "string"},
                    **_source_fields(),
                },
                "required": ["team", "amount_usd", "sportsbook", "wager", "reported_date", "source_url", "quote"],
                "additionalProperties": False,
            },
            handler=record_bet,
        ),
    ]
    now = datetime.now(timezone.utc)
    cutoff = cutoff or kickoff
    user = (
        f"Game: {away_name} ({away}) at {home_name} ({home}), kickoff {kickoff:%Y-%m-%d %H:%M} UTC.\n"
        f"Current time (UTC): {now:%Y-%m-%d %H:%M}. Cutoff: only reports from before {cutoff:%Y-%m-%d %H:%M} UTC.\n"
        "Find the public betting splits and any reported single wagers of $1 million or more on this game."
    )
    run = run_agent(MONEY_SYSTEM, user, tools, on_blocks=rec.on_blocks, client=client)
    return {
        "splits": splits,
        "bets": bets,
        "summary": run.final_text,
        "error": run.error,
        "usage": run.usage,
        "model": run.model,
        "generated_at": now.isoformat(),
    }


def money_inputs(payload: Optional[dict[str, Any]], away: str, home: str) -> dict[str, Any]:
    """Turn a money payload into scoring inputs. Only verified signals count."""
    out: dict[str, Any] = {"split": None, "bets": {away: [], home: []}}
    if not payload:
        return out
    verified_splits = [s for s in payload.get("splits", []) if s["status"] == VERIFIED]
    verified_splits.sort(key=lambda s: (s["market"] != "moneyline",))
    if verified_splits:
        s = verified_splits[0]
        other = home if s["team"] == away else away
        out["split"] = {
            s["team"]: (s["money_pct"], s["ticket_pct"]),
            other: (100 - s["money_pct"], 100 - s["ticket_pct"]),
            "source_url": s["source_url"],
            "market": s["market"],
        }
    for b in payload.get("bets", []):
        if b["status"] == VERIFIED and bet_class(b["amount_usd"]) and b["team"] in out["bets"]:
            out["bets"][b["team"]].append(b)
    return out

